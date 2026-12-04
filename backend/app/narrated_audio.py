"""Build reviewed narration and soundtrack mixes for the composition renderer."""
from dataclasses import dataclass
from enum import StrEnum
import re

from backend.app.storyplan import StoryPlanError


class VoiceoverMode(StrEnum):
    AI = "ai_voice"
    USER = "my_voice"
    NONE = "no_voiceover"


@dataclass(frozen=True)
class SoundtrackBed:
    """Normalized PCM identity and exact half-open sample window from reviewed settings.

    The caller must resolve authorization from a trusted receipt. This renderer-level
    object validates identity and timing, not project consent.
    """
    normalized_sha256: str
    source_samples: int
    start_sample: int
    end_sample: int
    gain_db: int = -12

    def __post_init__(self):
        if (not isinstance(self.normalized_sha256,str)
                or not re.fullmatch(r"[0-9a-f]{64}",self.normalized_sha256)):
            raise StoryPlanError("Soundtrack requires a normalized WAV digest")
        if (any(type(n) is not int for n in (self.source_samples,self.start_sample,self.end_sample))
                or not 0<=self.start_sample<self.end_sample<=self.source_samples
                or self.end_sample-self.start_sample < 4800):
            raise StoryPlanError("Soundtrack sample window is invalid")
        if type(self.gain_db) is not int or not -30<=self.gain_db<=-6:
            raise StoryPlanError("Narrated soundtrack gain must be between -30 and -6 dB")

    @property
    def length(self):
        return self.end_sample-self.start_sample


@dataclass(frozen=True)
class NarratedMix:
    voiceover: VoiceoverMode
    soundtrack: SoundtrackBed
    voice_volume: int = 100

    def __post_init__(self):
        if (not isinstance(self.voiceover,VoiceoverMode) or self.voiceover is VoiceoverMode.NONE
                or not isinstance(self.soundtrack,SoundtrackBed)):
            raise StoryPlanError("Ducking requires an explicit narrated voiceover mode and a soundtrack")
        if type(self.voice_volume) is not int or not 0<=self.voice_volume<=100:
            raise StoryPlanError("Voiceover volume must be between 0 and 100 percent")

    def graph(self, total_samples):
        """Use the approved speech clock. Duck the music only, then limit and trim."""
        music=self.soundtrack
        if music.length>total_samples:
            raise StoryPlanError("Soundtrack window exceeds the approved picture duration")
        fade_in=min(14400,music.length//4)
        fade_out=min(24000,music.length//4)
        tail=f"apad=whole_len={total_samples},atrim=end_sample={total_samples},asetpts=N/SR/TB"
        pcm="aresample=48000,aformat=channel_layouts=stereo"
        voice_level = "[voice]" if self.voice_volume==100 else f"[voice]volume={self.voice_volume/100:.2f}[levelled];[levelled]"
        return (
            f"[1:a]{pcm},{tail},asplit=2[voice][sidechain];"
            f"[2:a]{pcm},atrim=start_sample={music.start_sample}:end_sample={music.end_sample},"
            f"asetpts=N/SR/TB,volume={music.gain_db}dB,"
            f"afade=t=in:ss=0:ns={fade_in},afade=t=out:ss={music.length-fade_out}:ns={fade_out},"
            f"{tail}[bed];"
            "[bed][sidechain]sidechaincompress=threshold=0.035:ratio=5:attack=35:release=320:"
            "detection=rms[ducked];"
            f"{voice_level}[ducked]amix=inputs=2:duration=first:normalize=0,"
            f"alimiter=limit=0.84:attack=5:release=80:level=false:latency=true,{tail}[audio]"
        )
