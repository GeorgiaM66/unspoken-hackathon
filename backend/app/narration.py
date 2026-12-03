"""Offline narration values and review gates. No generation, TTS or rendering.

Citation checks cannot establish semantic entailment. Non-verbatim claims need
explicit human grounding review, separately from final content approval. Hashes
detect stale local approvals; they are not signatures or user authentication.
"""
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import re

from backend.app.evidence import _looks_like_emotion_assertion
from backend.app.storyplan import (AssetManifest, EvidenceReference, StoryPlanError,
    choice, collection, identifier, parse, text, unique)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode('utf-8')).hexdigest()


def _emotional_wording(value):
    # Additional conservative signals from the narration use case, not a
    # semantic classifier. Human review still checks undeclared/implicit claims.
    return _looks_like_emotion_assertion(value) or bool(re.search(
        r'\b(excited|anticipation|happy|joy|proud|pride|relieved|relief|powerless|afraid|anxious)\b',
        value, re.I))


@dataclass(frozen=True)
class VoiceConfiguration:
    """Future non-secret preference only; does not select or call a provider."""
    voice_id: str | None = None
    delivery: str = 'natural'

    def __post_init__(self):
        if self.voice_id is not None:
            identifier(self.voice_id, 'voice_id')
            if self.voice_id.startswith(('sk-', 'sk_')):
                raise StoryPlanError('Voice configuration cannot contain API keys')
        choice(self.delivery, ('natural', 'gentle', 'reflective'), 'voice.delivery')

    @classmethod
    def from_dict(cls, data):
        return parse(cls, data)


@dataclass(frozen=True)
class NarrationClaim:
    claim_id: str
    text: str
    kind: str
    evidence_references: tuple[EvidenceReference, ...]
    grounding_approval: str | None = None

    def __post_init__(self):
        identifier(self.claim_id, 'claim_id')
        text(self.text, 'claim.text')
        choice(self.kind, ('fact', 'internal_emotion'), 'claim.kind')
        collection(self.evidence_references, EvidenceReference, 'claim.evidence_references')
        unique(list(self.evidence_references), 'claim citations')
        if self.grounding_approval is not None and (not isinstance(self.grounding_approval, str)
                or not re.fullmatch('[0-9a-f]{64}', self.grounding_approval)):
            raise StoryPlanError('Invalid grounding approval fingerprint')

    @classmethod
    def from_dict(cls, data):
        return parse(cls, data, {'evidence_references': EvidenceReference})

    def _records(self, manifest):
        if not self.evidence_references:
            raise StoryPlanError(f'{self.claim_id}: missing evidence references')
        by_id = {e.reference_id: e for e in manifest.evidence}
        records = []
        for ref in self.evidence_references:
            record = by_id.get(ref.reference_id)
            if record is None or record.source != ref.source:
                raise StoryPlanError(f'{self.claim_id}: unknown or mismatched evidence {ref.reference_id}')
            records.append(record)
        if self.kind == 'internal_emotion' and not any(
                e.source == 'user_text' and e.kind == 'internal_emotion' for e in records):
            raise StoryPlanError(f'{self.claim_id}: emotional claims require confirmed user_text/internal_emotion')
        if self.kind == 'fact' and (_emotional_wording(self.text)
                                   or any(e.kind == 'internal_emotion' for e in records)):
            raise StoryPlanError(f'{self.claim_id}: emotion must be explicitly classified internal_emotion')
        return records

    def _binding(self, manifest):
        return _hash({'claim': {k: v for k, v in asdict(self).items() if k != 'grounding_approval'},
                      'story_id': manifest.story_id,
                      'evidence': [asdict(e) for e in self._records(manifest)]})

    def confirm_grounding(self, manifest):
        """Trusted human action: reviewer asserts ALL claims follow from sources.

        Never invoke automatically on generated output. Does not approve speech
        or promote visual observations/Reflection facts into confirmed emotions.
        """
        return replace(self, grounding_approval=self._binding(manifest))

    def validate(self, manifest):
        records = self._records(manifest)
        quotation = ' '.join(e.text.strip() for e in records)
        if self.grounding_approval is not None:
            if self.grounding_approval != self._binding(manifest):
                raise StoryPlanError(f'{self.claim_id}: grounding approval is stale')
        elif self.text != quotation:
            raise StoryPlanError(f'{self.claim_id}: paraphrase/translation requires explicit human grounding review')
        return self


@dataclass(frozen=True)
class NarrationSegment:
    segment_id: str
    position: int
    claims: tuple[NarrationClaim, ...]
    related_asset_ids: tuple[str, ...] = ()
    delivery_hint: str | None = None

    def __post_init__(self):
        identifier(self.segment_id, 'segment_id')
        if type(self.position) is not int or self.position < 0:
            raise StoryPlanError('segment.position must be a nonnegative integer')
        collection(self.claims, NarrationClaim, 'segment.claims', nonempty=True)
        if not isinstance(self.related_asset_ids, tuple):
            raise StoryPlanError('related_asset_ids must be a tuple')
        for asset in self.related_asset_ids:
            identifier(asset, 'related_asset_id')
        unique(list(self.related_asset_ids), 'related assets')
        if self.delivery_hint is not None:
            choice(self.delivery_hint, ('natural', 'gentle', 'reflective'), 'delivery_hint')

    @property
    def text(self):
        # All spoken text is covered by claims; there is no uncited prose field.
        return ' '.join(c.text for c in self.claims)

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise StoryPlanError('NarrationSegment: expected an object')
        values = dict(data)
        if 'related_asset_ids' in values:
            if not isinstance(values['related_asset_ids'], list):
                raise StoryPlanError('related_asset_ids must be an array')
            values['related_asset_ids'] = tuple(values['related_asset_ids'])
        return parse(cls, values, {'claims': NarrationClaim})


@dataclass(frozen=True)
class NarrationPlan:
    narration_id: str
    story_id: str
    title: str
    segments: tuple[NarrationSegment, ...]
    version: int = 1
    output_language: str = 'en'
    voice: VoiceConfiguration = VoiceConfiguration()
    review_status: str = 'unreviewed'
    approval_scope: str | None = None
    approved_fingerprint: str | None = None

    def __post_init__(self):
        identifier(self.narration_id, 'narration_id')
        identifier(self.story_id, 'story_id')
        text(self.title, 'title')
        collection(self.segments, NarrationSegment, 'segments', nonempty=True)
        if type(self.version) is not int or self.version < 1:
            raise StoryPlanError('version must be a positive integer')
        choice(self.output_language, ('en',), 'output_language')
        if not isinstance(self.voice, VoiceConfiguration):
            raise StoryPlanError('voice must be VoiceConfiguration')
        unique([s.segment_id for s in self.segments], 'segment IDs')
        unique([c.claim_id for s in self.segments for c in s.claims], 'claim IDs')
        if [s.position for s in self.segments] != list(range(len(self.segments))):
            raise StoryPlanError('segment positions must match array order from zero')
        choice(self.review_status, ('unreviewed', 'user_confirmed'), 'review_status')
        if self.approval_scope is not None:
            choice(self.approval_scope, ('technical_test', 'final'), 'approval_scope')
        if self.review_status == 'unreviewed' and (self.approval_scope is not None or self.approved_fingerprint is not None):
            raise StoryPlanError('Unreviewed narration cannot carry approval')

    @property
    def text(self):
        return '\n\n'.join(s.text for s in self.segments)

    def _binding(self, manifest):
        content = asdict(self)
        content.pop('approved_fingerprint')
        content.pop('review_status')
        cited = {r.reference_id for s in self.segments for c in s.claims for r in c.evidence_references}
        return _hash({'plan': content, 'evidence': [asdict(e) for e in manifest.evidence if e.reference_id in cited]})

    def validate(self, manifest, *, for_export=False, scope='final'):
        if not isinstance(manifest, AssetManifest) or manifest.story_id != self.story_id:
            raise StoryPlanError('Narration requires its matching AssetManifest')
        choice(scope, ('technical_test', 'final'), 'export scope')
        # A first-person voice check, not a complete grammar/language classifier.
        if not re.search(r"\b(I|I'm|I've|I'd|my|me|mine)\b", self.text, re.I):
            raise StoryPlanError('Personal narration must speak in first person')
        if re.search(r'[\u3400-\u9fff]', self.text):
            raise StoryPlanError('Narration output must be English; original evidence may remain Chinese')
        assets = {a.asset_id for a in manifest.assets}
        for segment in self.segments:
            if any(a not in assets for a in segment.related_asset_ids):
                raise StoryPlanError(f'{segment.segment_id}: unknown related asset')
            for claim in segment.claims:
                claim.validate(manifest)
                for record in claim._records(manifest):
                    if record.asset_id is not None and record.asset_id not in segment.related_asset_ids:
                        raise StoryPlanError(f'{claim.claim_id}: asset-specific citation requires matching related asset')
        if self.review_status == 'user_confirmed':
            if self.approval_scope is None or self.approved_fingerprint != self._binding(manifest):
                raise StoryPlanError('Narration approval is missing or stale for this content/version/evidence')
        if for_export and (self.review_status != 'user_confirmed' or self.approval_scope != scope):
            raise StoryPlanError('Narration requires explicit approval for the requested export scope')
        return self

    def approve(self, manifest, *, scope):
        """Explicit trusted human action, separate from StoryPlan approval."""
        self.validate(manifest)
        choice(scope, ('technical_test', 'final'), 'approval_scope')
        candidate = replace(self, review_status='user_confirmed', approval_scope=scope)
        return replace(candidate, approved_fingerprint=candidate._binding(manifest))

    def edit_segment(self, segment):
        if segment.segment_id not in {s.segment_id for s in self.segments}:
            raise StoryPlanError('Cannot edit an unknown segment')
        return replace(self, segments=tuple(segment if s.segment_id == segment.segment_id else s for s in self.segments),
                       version=self.version+1, review_status='unreviewed', approval_scope=None, approved_fingerprint=None)

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise StoryPlanError('NarrationPlan: expected an object')
        values = dict(data)
        if 'voice' in values:
            values['voice'] = VoiceConfiguration.from_dict(values['voice'])
        return parse(cls, values, {'segments': NarrationSegment})

    @classmethod
    def from_generated_dict(cls, data):
        """Untrusted/generated input must not grant approval at either level."""
        if not isinstance(data, dict) or not isinstance(data.get('segments'), list):
            raise StoryPlanError('Generated narration requires an object and segments array')
        if any(k in data for k in ('review_status', 'approval_scope', 'approved_fingerprint')):
            raise StoryPlanError('Generated narration cannot supply approval fields')
        for segment in data.get('segments', []):
            if not isinstance(segment, dict) or not isinstance(segment.get('claims'), list):
                raise StoryPlanError('Generated narration segments require a claims array')
            if any(not isinstance(c, dict) for c in segment['claims']):
                raise StoryPlanError('Generated narration claims require objects')
            if any('grounding_approval' in c for c in segment.get('claims', [])):
                raise StoryPlanError('Generated claims cannot supply grounding approval')
        return cls.from_dict(data)
