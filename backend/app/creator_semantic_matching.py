"""Bounded editorial relevance over validated visual observations."""

import re
import unicodedata

from backend.app.creator_visuals import OBSERVABLE_TERMS


# General visual relationships. Terms may contribute to multiple concepts.
CONCEPTS = {
    "art": ("art", "artwork", "artworks", "sculpture", "sculptures", "statue", "statues", "painting", "paintings",
            "winged figure"),
    "architecture": ("architecture", "architectural", "building", "buildings", "facade", "facades",
                     "arch", "arches", "architectural model", "pyramid"),
    "structural_detail": ("structure", "structural detail", "structural details", "architectural model",
                          "columns", "arches", "ceiling", "railing"),
    "interior_space": ("inside", "interior", "interiors", "indoor", "corridor", "hall", "room"),
    "lighting": ("light", "lighting", "warm light", "bright light", "low light", "chandeliers"),
    "transport": ("train", "trains", "railway", "locomotive", "bus", "tram"),
    "garden": ("garden", "gardens", "flowerbed", "flowerbeds", "greenhouse"),
    "detail": ("detail", "details", "close-up", "texture", "pattern"),
}
ATMOSPHERIC = {"lighting", "interior_space"}


def words(value):
    folded = unicodedata.normalize("NFKD", value.casefold())
    return tuple(re.findall(r"[^\W_]+", "".join(c for c in folded if not unicodedata.combining(c))))


ALIASES = {concept: {words(term) for term in terms} for concept, terms in CONCEPTS.items()}


def concepts(value, *, phrase_search=False):
    tokens = words(value)
    return {
        concept for concept, aliases in ALIASES.items()
        if tokens in aliases or (phrase_search and any(
            tokens[start:start + len(alias)] == alias
            for alias in aliases for start in range(len(tokens) - len(alias) + 1)
        ))
    }


def semantic_candidates(caption, intent, visual_evidence):
    """Return review-only candidates from the validated real-photo results."""
    requirements = concepts(caption, phrase_search=True)
    candidates = []
    for asset_id, visual in visual_evidence.items():
        relationships = []
        editorial_basis = []
        for index, row in enumerate(visual["observations"]):
            category, term = row["category"], row["term"]
            standard = row["standardized_term"]
            if row["certainty"] != "observed" or (standard and standard not in OBSERVABLE_TERMS[category]):
                continue
            evidence = dict(observation_index=index, category=category, term=term)
            overlap = concepts(term) & requirements
            if overlap:
                relationships.append(dict(**evidence, shared_concepts=sorted(overlap)))
            if intent == "close_story" and category == "framing" and words(term) == ("close", "up"):
                editorial_basis.append(evidence)
            if intent == "establish_context" and category == "framing" and words(term) == ("wide",):
                editorial_basis.append(evidence)
        shared = {concept for row in relationships for concept in row["shared_concepts"]}
        if shared:
            classification = "contextual" if shared - ATMOSPHERIC else "atmospheric"
        elif not requirements and intent == "close_story" and editorial_basis:
            classification = "editorial"
        else:
            continue
        candidates.append(dict(asset_id=asset_id, classification=classification, relationships=relationships,
                               shared_concepts=sorted(shared), editorial_basis=editorial_basis,
                               human_confirmation_required=True, establishes_location=False))
    order = ("contextual", "atmospheric", "editorial")
    candidates.sort(key=lambda row: (order.index(row["classification"]), -len(row["shared_concepts"]),
                                     -bool(row["editorial_basis"]), row["asset_id"]))
    return dict(concepts=sorted(requirements), visual_intent=intent, candidates=candidates)


def bridge_review(scene_rows, verified_ranking, visual_evidence):
    """Combine existing evidence ranking and semantic suggestions without assigning any asset."""
    scenes = []
    for row, verified in zip(scene_rows, verified_ranking["scenes"], strict=True):
        review = semantic_candidates(row["caption"], row["visual_intent"], visual_evidence)
        verified_candidates = ([verified["recommended"]] if verified["recommended"] else []) + verified["alternatives"]
        by_asset = {item["asset_id"]: item for item in review["candidates"]}
        ranked = []
        for evidence in verified_candidates:
            item = by_asset.pop(evidence["asset_id"], {})
            if item:
                item = dict(item, semantic_classification=item["classification"])
            ranked.append(dict(item, asset_id=evidence["asset_id"], classification=evidence["match_type"],
                               verified_evidence=evidence, human_confirmation_required=True,
                               establishes_location=False))
        ranked.extend(by_asset.values())
        scenes.append(dict(scene_id=verified["scene_id"], caption=row["caption"], concepts=review["concepts"],
                           visual_intent=review["visual_intent"], candidates=ranked,
                           outcome="review_required" if ranked else "no_suitable_asset"))
    top = {scene["candidates"][0]["asset_id"] for scene in scenes if scene["candidates"]}
    listed = {item["asset_id"] for scene in scenes for item in scene["candidates"]}
    return dict(scenes=scenes, assets_without_top_recommendation=sorted(set(visual_evidence) - top),
                assets_without_any_recommendation=sorted(set(visual_evidence) - listed),
                unmatched_scenes=[scene["scene_id"] for scene in scenes if not scene["candidates"]],
                approval=None, note="Semantic and editorial rankings do not establish factual or location evidence.")
