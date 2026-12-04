# Unspoken

*Stories you feel, but rarely tell.*

**Turn real memories into meaningful short films.**

Unspoken is an AI-powered personal storytelling studio that helps people transform their memories, photos, and videos into personal films without professional editing skills.

Unspoken starts with your real experiences. It grounds storytelling in user-provided memories and visual evidence while keeping you in control of the narrative, creative direction, and final film. AI helps you tell your story. You decide what it says.

[Product website](https://withunspoken.com) · [Open Creator](https://withunspoken.com/creator/)

Hosted Creator may require authorized credentials. AI availability depends on the session.

## Demo Video

[Watch the full demo on YouTube](https://youtu.be/KABThw6uB2A) · 2:58

[![Unspoken demo video thumbnail](https://i.ytimg.com/vi/KABThw6uB2A/hqdefault.jpg)](https://youtu.be/KABThw6uB2A)

## Product screenshots

The workflow below follows the Creator interface from gathering memories through making and keeping a film.

![Landing and the Create your story entry point](docs/screenshots/01-landing.webp)

*Landing introduces the studio and opens the story workflow.*

![Discover & Shape with a reviewed story and supporting evidence controls](docs/screenshots/05-discover-and-shape.webp)

*Discover & Shape lets you inspect story evidence and approve the draft.*

![Creative settings with soundtrack excerpt and optional reference rhythm](docs/screenshots/07-creative-settings.webp)

*Creative settings let you choose the music excerpt and optionally use a reference rhythm.*

![Keep with the rendered film, playback, download, and editing controls](docs/screenshots/09-keep.webp)

*Keep lets you play, download, and refine a rendered film.*

## Core capabilities

- **Multimodal storytelling and media recommendations.** When enabled, AI can interpret selected visual material alongside the memories you describe, then suggest a story and visual matches. You choose which media to use and can replace imperfect matches.
- **Natural AI Voice and My Voice.** Where AI generation is enabled, select Coral, Cedar, or Marin. You can also upload your own recording or continue without narration. Review the spoken words and confirm the recording before caption timing is used.
- **Music-aware editing.** Preview a soundtrack, choose an excerpt, and optionally match cuts to measured beats and onsets where the media and timing allow.
- **Reference-inspired rhythm.** Analyze the pace of a reference video and optionally apply its cut rhythm to your own media. The curated Paris typography experiment includes human editorial decisions.
- **Human creative control.** Review the story, recording, and final settings. After rendering, refine visuals or captions, adjust voice and music levels, and revisit earlier verified versions.

## From a memory to a film

1. **Begin & Gather.** Write the memory in your own words. Add photos or short clips and choose which items can appear in the film.
2. **Discover & Shape.** Check the story against what you shared, inspect the available evidence, and edit before approving. Choose AI Voice where available, upload your own recording, or continue with No Voice. Review the spoken text and caption timing when using a recording. Choose music or a reference rhythm if you want them, then review the film settings and create the film.
3. **Keep.** Play or download the verified MP4. Replace a shot, trim a clip, adjust sound balance, or fine-tune captions where the inputs support it. Keep earlier versions available for comparison and download.

## Evidence and editorial control

Creator keeps track of which details came from the memories you entered and which came from optional visual observations. Inspect evidence alongside the draft, revise or omit details, and approve the story before moving to film settings. AI suggestions can be incomplete or mistaken. You decide what belongs in the final film.

## Technical architecture

React and TypeScript run in a Vite frontend. The Python 3.13 API stores projects, approvals, and render jobs in SQLite, with media on disk. Optional AI proposes story and visual evidence or produces a private voice candidate. Human approval binds the inputs used by the deterministic compositor. The local worker encodes with FFmpeg and libass, verifies the result with FFprobe, and exposes the verified artifact for playback and download.

The caption pipeline schedules readable phrases against the recording. If the primary schedule cannot fit, a bounded fallback uses available speech timing evidence to regroup captions while preserving the spoken words and their order. Infeasible timing stays in manual review.

```mermaid
flowchart LR
    A["React and TypeScript Creator"] --> B["Python project API"]
    B --> C[("SQLite and media storage")]
    B -. "Optional, consent-gated" .-> D["Story, Vision, and Speech providers"]
    D -. "Recommendations or recording candidate" .-> B
    B --> E["Human review and approvals"]
    E --> F["Deterministic composition plan"]
    F --> G["FFmpeg and libass render worker"]
    G --> H["FFprobe verification"]
    H --> I["Keep player, download, and film history"]
```

## Built with Kiro

Kiro supported requirements, specifications, architecture and initial implementation. The [MVP requirements](.kiro/specs/unspoken-mvp/requirements.md), [implementation tasks](.kiro/specs/unspoken-mvp/tasks.md), and [narration bridge](.kiro/specs/story-editor/phase-2b-narration-bridge.md) show how traceable story evidence and user approval became implementation and acceptance work. Codex contributed to later implementation, verification, and release preparation.

## Local installation and offline demo

Use Windows, PowerShell 7, Python 3.13, Node.js 22.13 or later on the 22.x line (or 24.x), and npm. Put FFmpeg and FFprobe on PATH and use the installed Segoe UI font. The verified FFmpeg 9.1 Essentials build includes libass, x264, AAC, xfade, and alimiter latency compensation. The Creator service uses the Python standard library. The Node lockfile pins frontend dependencies. Keep the local server on loopback.

Open PowerShell 7 in the source root with `pwsh -NoLogo`. Run:

```powershell
python make_demo_photos.py
python -m backend.ui.story_creation_server --database local-data/projects.sqlite3 --port 8868 --frontend-port 5268 --enable-mixed-media --enable-render --enable-narrated-render --soundtrack-catalog data/creator/soundtrack-library/catalog.json
```

In a second PowerShell window:

```powershell
Set-Location frontend
npm ci
.\node_modules\.bin\tsc.cmd --noEmit -p tsconfig.creator.json
.\node_modules\.bin\vite.cmd build --config vite.creator.config.ts
$env:CREATOR_API_PORT = '8868'
.\node_modules\.bin\vite.cmd preview --config vite.creator.config.ts --port 5268
```

Open [Creator](http://127.0.0.1:5268/creator/). Enter “I opened the window and heard the rain. I made a cup of tea.” Add the generated PNGs from `outputs/demo-photos`, continue to the local draft and approve it. Choose No Voice and a library track or no music. Create the film, then play and download it in Keep. To try My Voice, record the exact story locally, upload the recording after Story approval, review the spoken text, and confirm the recording and timing before creating the film.

## Testing

From the source root:

```powershell
python -m unittest backend.tests.test_creator_narration backend.tests.test_story_creation_photos backend.tests.test_creator_mixed backend.tests.test_creator_reference backend.tests.test_creator_music
```

From `frontend`, after `npm ci`:

```powershell
.\node_modules\.bin\vitest.cmd run --config vite.creator.config.ts --environment jsdom src/creator/NarrationReview.test.tsx
```

## Optional AI configuration

Leave the API key variables listed in [.env.example](.env.example) unset for local offline operation. The file documents available server variables and is not loaded automatically. Local drafting uses the entered memories and manual media selection. My Voice, soundtrack selection, rendering, playback, editing, and download can run with providers off.

For optional AI, configure the relevant provider key in the backend process environment and enable only the operation you intend to authorize. The server exposes `--enable-live-story`, `--enable-live-vision`, and `--enable-live-speech` and supports a reviewed-request binding for an exact operation. Run `python -m backend.ui.story_creation_server --help` for the options. Keep credentials out of the frontend. Requests require review and consent. Hosted availability is managed separately.

For a protected hosted installation in Judge Mode, `UNSPOKEN_FORMAL_JUDGE_POLICY_FILE` can point to an absolute, root-owned JSON file protected from non-owner writes. Use integer limits for cumulative workspace reservations in microdollars (`workspace_micro`), paid slots (`paid_slots`), saved projects (`saved_projects`), operation counts (`story_limit`, `vision_limit`, `speech_limit`), local Speech attempts (`local_speech_limit`), and the authorization cutoff in Unix seconds (`expires_at`). The service rejects invalid policies. Omitting the file preserves the conservative defaults. Historical reservations and the shared ceiling continue to apply.

## Privacy and limitations

- The local server writes the selected media and project data to disk. Keep its database, render output, and any personal uploads outside version control. Optional AI sends the reviewed request to the selected provider on authorization.
- The tested local setup is Windows with the listed media tools and font. The provider-off draft and manual media selection work with user-supplied material. Live story and visual suggestions and new AI voice generation require an enabled provider session.
- Evidence and visual recommendations are best effort. Review the draft and replace shots where the suggested match falls short. Review spoken words and caption boundaries before rendering.
- Music timing is estimated, and cut alignment depends on the material available. Reference adaptation is limited to supported rhythm cues. The hosted Paris films are curated showcases, including an editorial typography experiment.
- The local source bundle includes synthetic sample generation and the soundtrack library. Hosted Paris footage and voice auditions are available only in the hosted experience.
- Historical reference and film-history demonstrations used development or synthetic fixtures to check specific behavior. The current local walkthrough uses procedural images and the Creator workflow.

## Attribution and licensing

The [MIT License](LICENSE) covers the released software source, including commercial reuse under its terms. The eight runtime SVGs may be redistributed with the software. The bundled soundtrack recordings retain their CC0 terms. Product branding and trademarks are reserved. The four README screenshots are published with permission, and the screenshots and personal imagery remain outside the software license. See [Third-party notices](THIRD_PARTY_NOTICES.md) for the exact asset scope and credits.
