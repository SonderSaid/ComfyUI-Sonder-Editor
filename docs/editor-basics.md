# Editor Basics

How the Sonder Editor surface is organized and how you edit on it: the layout,
the timeline, every item type you can place, the viewport and its panes, and
the gestures and shortcuts that move them around.

This page covers editing. For selections, guides, Drivers, templates and the
render queue, see [Generating](generating.md); for prompts,
[Prompts](prompts.md). For the asset gallery,
inspection, and export, see [Assets & Gallery](assets-and-gallery.md).

![The Sonder Editor in fullscreen: the Assets tab at the left with the gallery and a selected take, the viewport split into two panes showing a take of a boy as a warrior with lightning in his eyes beside the original footage on its Driver lane, and the timeline below with named video, audio and Driver lanes](images/editor.webp)
<p align="center"><em>Assets at the left, two viewport panes (the take and the
original footage), and the timeline below.</em></p>

## Opening the editor

### The node card

Add the **Sonder Editor** node to your graph: double-click an empty spot on the
canvas, type **Sonder Editor** and pick it. Closed, the node shows a card with
the **project** selector, the project's size, length and selection, and
**Assets**, **Preview** and **Queue** buttons that open small panels without
leaving the graph.

![The Sonder Editor node card with a project loaded and its Preview module expanded](images/node-card.webp)

### Fullscreen

Click **Open Editor** on the card. The editor covers the browser window, and
the card shows a placeholder until you click **✕ Exit** at the top right.

If edits are still saving, the editor closes when they finish. **Leave anyway**
closes it at once, and those edits may be lost.

### Mount in Tab

**Mount in Tab**, at the top right of the editor, moves the editor into a
browser tab of its own, so the editor and the graph are both in view. On the
canvas, the card's button reads **Open Mounted Editor** and brings that tab
forward. If the tab was closed without exiting, click **Force Release** on the
card.

The tab works only while the workflow you opened it from is on screen on the
ComfyUI page. If you close that page or switch to another workflow, the tab
pauses until yours is back on screen. If it doesn't reconnect, click
**Reconnect it** on the card.

Reloading the tab keeps your scene and any run in progress.

## Creating a project

A project is a folder holding its media, scenes and generated takes, under
`ComfyUI/output/sonder-projects/`.

1. On the **Sonder Editor** card, click the **project** selector and choose
   **+ Create New**.
2. Type a name in **project_name** and set **fps**, **width** and **height**.
3. Click **Create**. The card switches to the new project.

To open another project, choose it in the same selector. Inside the editor,
**+ Scene** at the top adds a scene to the project, and the scene pill beside
it switches scenes.

## One project in two ComfyUI servers

If more than one ComfyUI server opens the same projects, for example two
servers generating takes for different scenes of one project, turn on
**Settings ▸ Server ▸ Share Projects Between ComfyUI Servers** in every one of
them before you open a project in more than one. **Settings** is the gear at
the right of the timeline toolbar.

Keep shared projects on a local drive: the setting needs file locks, and two
computers opening a project on a network drive may not be protected.

## Screen layout

From top to bottom:

1. **Header bar** — project pill, scene switcher (‹ › and the scene pill),
   **+ Scene**, and **Mount in Tab** / **✕ Exit**.
2. **Top row** — the **Assets | References | Controls sidebar** on the left (Assets keeps
   the **Render Queue** panel docked at its bottom) and the **Viewport** in the center with its
   transport bar (Play, frame counter, clickable progress bar).
3. **Toolbar** — grouped controls: undo/redo, the generation-window block,
   timeline tools, view tools, queue & export, scene geometry, and the
   **?** shortcut overlay and **⚙** Settings buttons.
4. **Timeline** — the multi-lane editing canvas. Inline item editors appear
   directly beneath it.

The sidebar width and timeline height are drag-resizable and remembered
between sessions (**Settings ▸ Layout & UI Scale ▸ Reset Layout Section**
clears them).

The **References** tab is covered in [References](references.md).

## Run status

While a run is going, a card at the bottom right shows what it is doing.

- **▾** collapses the card to one line; **▴** opens it again.
- **✕** hides the card until every waiting run has finished. The runs go on.
- To bring the card back, click the progress pill in the header bar, then
  **Show Card**. On the ComfyUI canvas, click the small chip.
- To move the card, drag it by its title. Double-click the title to put it
  back. On the canvas you can also drag the small chip; the card opens where
  you leave it. The canvas and the editor each keep their own place.

To look up a result, open the **Runs** list with **☰** on the card, or with the
pill. It shows what is running, what waits, and the last 10 results with their
scene, range and time. Reloading the page clears it.

After your first run, **Runs** stays in the header bar and, as a small chip, on
the canvas. **✕** on the chip removes it until the next run.

To follow a run while you use another program:

- **⧉** on the card moves it into a small window that stays on top. Close that
  window to bring the card back.
- **Settings ▸ Notifications ▸ Notify Me When a Run Finishes** sends one
  browser notification when all your runs have ended, or at once when one fails.
  You get none while the canvas or the editor is in view, so minimize the browser
  or switch to another tab. Close the small window from **⧉** too: while it is
  open, it shows the end instead. The browser asks for your permission the first
  time. Keep the workflow you ran open: runs left in another workflow tab send
  none.
- With **Mount in Tab** and in a Sonder App, the browser tab's title shows the
  progress.

If **⧉** is missing, open the collapsed card with **▴**. If it is still missing,
your browser does not support it, or you opened ComfyUI through a plain `http://`
network address. Notifications don't work through such an address either.

To see less, open **Settings ▸ Notifications ▸ Run Status**:

- **Pill Only** shows no card. The editor keeps the progress pill, the canvas
  shows nothing of a run but its result, as a message.
- **Off** shows only runs that fail, and has no **Runs** list.

## The timeline

### Track order (top to bottom)

1. **Video lanes** (V1, V2, …) — stack for compositing; the higher-numbered
   lane renders in front.
2. **Audio lanes** (A1, A2, …) — independent of each other.
3. **Driver lanes** — one Driver clip per lane (conditioning, not output).
4. **Reference lanes** (R1, R2, …) — scope Library members over a range
   (conditioning, not output).
5. **Guides** — a fixed track of guide-frame markers.
6. **Global** — the always-on scene-wide prompt.
7. **Prompt** — timed prompt sections.

### Lane headers

Each media lane header has three independent controls plus the label:

- **▾ Collapse** — folds the lane to make room on the timeline.
- **🔒 Lock** — prevents selecting and editing items on that lane.
- **👁 / 🔊 Hide** — excludes the lane from preview and generation.
- **Label** — drag across headers to select multiple lanes; rename via
  right-click.

Clicking a collapse/lock/hide icon on a selected header applies that state to
every selected lane at once.

The fixed **Guides / Global / Prompt** headers carry a **☰** icon:
**Guide Management** on Guides, and
[Prompt Management](prompts.md#opening-prompt-management) on Global and
Prompt.

### Navigation

| Gesture | Action |
|---|---|
| Wheel | Scroll lanes vertically |
| Ctrl+Wheel | Pan horizontally |
| Shift+Wheel | Zoom |
| Ruler click/drag | Move the playhead |
| Drag empty timeline space | Box-select items |
| Drag across lane headers | Select lanes |

## Item types

### Video clips

A video or image asset on a video lane. Lanes composite top-down with
per-clip opacity. Click selects (a linked clip selects its whole group);
double-click isolates one item and opens its inline editor (start, opacity,
visibility, fit mode). Drag moves and edge-drag trims; to trim a very narrow
clip, zoom in first.

Drop a clip on another clip to swap them. A locked or linked clip can't be
swapped.

Each clip has a **fit mode** for when its aspect ratio differs from the
scene: *Fit (black bars)*, *Fit (edge pad)* (default — pads by replicating
the source edge), *Fill (crop)* with a crop anchor, or *Stretch*.

### Audio tracks

An audio asset, or the sound of a video, on an Audio lane, drawn with its
waveform. Move, trim, split and mute work as for video clips; double-click
opens its start, volume and mute.

Where to drop an audio file or a video's sound is in
[Dropping assets onto the timeline](#dropping-assets-onto-the-timeline). Keep
one copy of a sound; placing it twice doubles what you hear. To mute only the
sound of a linked clip, see [Linked groups](#linked-groups).

### Guide frames

A reference image keyed to one frame on the Guides track, used for generation
conditioning and as the viewport animatic. A guide "holds" until the next
guide (or scene end). Create one by dropping an image on the Guides track,
using **Add Frame to Guides** on a clip (captures the clip's frame at the
playhead) or on a viewport pane (the frame the pane shows), or from Guide
Management. Guides have a strength (0–1) and can be
muted, replaced in place, or re-keyed.

### Driver clips

A Driver uses a clip to steer generation without appearing in the output.
To create one, right-click a Video clip and choose **Convert to Driver**.
To show it as footage again, right-click it and choose
**Convert to Render Clip**. For the graph connections, follow
[Drive with a control video](getting-started.md#drive-with-a-control-video).

Each Driver lane holds one clip. Drivers appear in **Animatic** preview;
they cannot be split. Use separate lanes for separate conditioning sources.

### Reference items

A [Reference item](references.md#reference-lanes) places Library members over
a range of frames. Drag to move it; trim its edges to change the range. To
give it an exact range, set **In** and **Out**, then right-click the item and
choose **Set Reference to Selection**.

Create one by dragging a Reference from the **References** sidebar onto the
timeline. Dropping on the **ruler** always makes a new lane; dropping on an
existing lane stages into it. Stage image/video references separately from
voice-reference audio.

An expanded Library card also offers **Add to timeline**, which stages at the
playhead on the first compatible lane, making a new one only if none fits.

Lane rules, recipes, and what a lane resolves to for a generation window are in
[References](references.md).

### Prompt sections

A text range on the Prompt lane. A section holds until the next section
starts, and its fields come from the project's **Channel Template** — a new
project starts on **Standard**, one plain text field, while other templates
split it into labelled channels or a model's own field set. Double-click
empty lane space to create one; double-click a section to edit its text
inline. The lane is no-overlap: drags abut neighbors or swap with the hovered
section. How sections compose into the generation prompt, and which templates
exist, is covered in [Prompts](prompts.md).

### The Global prompt

The **Global** bar spans the whole scene and can't be moved or split. Its text
goes in front of every Prompt section's text: put what holds for the whole
scene there (style, place, characters), and what happens at a moment in a
Prompt section. Double-click the bar and type. There is no **Create** button:
Global keeps your text when you press Enter or click elsewhere, and **Esc**
discards what you typed.

### Linked groups

Any mix of items can be **linked** (badge A…Z): move, delete, split, and mute
act on the whole group. Single-click selects the whole group;
**double-click isolates one member** for properties such as volume or
opacity, while mute still affects the group. Video+audio drops and generated
takes link automatically (**Link Dropped Video + Audio** under **Settings ▸
Timeline Behavior**, **Link Take Video + Audio** under **Settings ▸ Render**). Right-click **Unlink Linked Items**
before muting only one member.

## Editing gestures

![Three takes on a Video lane: the middle one is dragged left and snaps to the first with a dashed guide, its right edge is trimmed out and snaps to the third, then the C key and a click split it in two](images/editing-gestures-loop.webp)

- **Snapping** (`S` to toggle, or the **Snap** button above the timeline)
  pulls a dragged item's start **or end**, and a trimmed edge, to nearby
  clip, audio, prompt and Reference item edges, guides, the playhead, In/Out
  and the scene's ends, with a dashed snap guide line where it lands. When
  several items move together, the one you grabbed and the outer edges of
  the group snap. The distance (in frames) and each kind of target are in
  **Settings** (the gear at the right of the timeline toolbar) ▸ **Timeline
  Behavior**. Two more switches there are off by default: **Snap Playhead on
  the Ruler** pulls the playhead to those targets when you click or drag on
  the ruler, and **Snap Razor Cuts** moves a Razor cut to a target inside
  the item you click.
- **Razor mode** (`C`, or **✂ Cut** above the timeline): click a clip, audio track, prompt section or Reference
  item to split it at that point (with **Snap Razor Cuts** on, at the snap
  guide shown while you hover, when a target is close). **⌇ Split Here** does
  the same to everything selected, at the playhead; it acts only on the
  **selection**.
- **Muting** (`M`): mutes/unmutes the selected items.
- **Deleting** (`Del`/`Backspace`): deleting the last item on a video/audio
  lane also removes the now-empty lane.
- **Undo** (`Ctrl+Z` / `Ctrl+Y`) covers timeline edits.

![A working timeline: imported clips, placed takes, a Driver lane, guide frames, and prompts](images/timeline-editing.webp)

### Dropping assets onto the timeline

Where you drop a gallery asset decides what happens:

- **The ruler strip** (the frame numbers at the top) → always a **new lane**.
  A video → a Video lane; audio → an Audio lane; a video with sound → both,
  linked. This is the only drop that places picture and sound together.
- **An existing lane** → that lane only. A video with sound on a **Video** lane
  places the picture; on an **Audio** lane, the sound. Audio on a Video lane is
  refused.
- **The Guides track** → an image dropped there becomes a guide frame.
- A take keeps the trim it was generated with, and in its own scene its
  original time; see
  [Placing a take again](assets-and-gallery.md#placing-a-take-again).

## The viewport

The center panel previews the scene at the playhead: all visible render clips
composite in lane order, guide frames render beneath video as an animatic
layer, and Driver clips don't show.

- **Animatic mode** (`A`) hides all video lanes so you see only guides and
  Driver reference playback.
- **Playback preferences** (loop selection, auto-scroll, return-to-start,
  playback resolution) are personal and live in Settings ▸ Playback.
- A clip your browser can't play (ProRes, Lossless FFV1 and the like) shows
  its [proxy](assets-and-gallery.md#proxies).

### Panes

The viewport can show up to four things at once. At the right of the bar
above the viewport, click **1**, **2**, **3** or **4** to choose how many
panes show.

With two or more panes, small picture buttons appear to the right of the
numbers: **Row** and **Column**, plus **Grid** with three or four panes.
Hover over one to see its name:

- **Row**: the panes sit side by side.
- **Column**: the panes are stacked from top to bottom.
- **Grid** (three or four panes only): four panes form two rows of two;
  three panes show one large pane on the left and two stacked on the right.

Each pane has a source button at its top left that names what it shows (the
first pane reads **Composite ▾**, the others **Guides ▾**). Click it and
choose:

- **Editor**: **Composite** (the scene preview described above), **Guides**
  (the guide frame at the playhead) or **Driver 1**, **Driver 2**… (that
  Driver lane's frame at the playhead).
- **Views**: outputs of your workflow that you have already added. See
  [Output Views](generating.md#output-views).
- **Add output…**: the workflow's output nodes that have no View yet. Click
  one to add it as a View and show it in this pane.
- **Sampling previews**: samplers whose picture you can watch while they run.
  See [Watch a sampler while it runs](getting-started.md#watch-a-sampler-while-it-runs).

![The viewport in three panes, Grid: the scene preview on the left, a KSampler's last preview top right reading Last preview · step 10/10, and a Preview Image pane whose source menu is open on Editor, Views, Add output… and Sampling previews](images/viewport-panes.webp)
<p align="center"><em>Three panes in <strong>Grid</strong>, with the pane count
and arrangement buttons outlined. The bottom pane's source menu is
open.</em></p>

Each workflow remembers its own panes.

Right-click a pane that shows an output to add it to the gallery or save its
file: see [Keeping an output](generating.md#keeping-an-output). Right-click
the **Composite** pane, or a View pane showing a picture, to place, save or
copy its frame: see [Frames from a pane](generating.md#frames-from-a-pane).

<a id="safety--recovery"></a>
Deleted assets go to the **Trash**, and missing files can be relinked: see
[Asset lifecycle & safety](assets-and-gallery.md#asset-lifecycle--safety).

## Keyboard shortcuts

Press **?** in the editor for this list in-app. Shortcuts never fire while
you're typing in a text field.

### Playback

| Key | Action |
|---|---|
| Space | Play / Pause |
| ← / → | Frame back / forward |
| Shift+← / → | 10 frames back / forward |
| Home / End | First / last frame |

### Selection

| Key | Action |
|---|---|
| I / O | Anchor/set In / Out at the playhead (template-snapped) |
| X | Clear selection |

### Tools & editing

| Key | Action |
|---|---|
| C | Toggle razor / cut mode |
| M | Mute / unmute selected item(s) |
| S | Toggle snapping |
| T | Toggle timecode display |
| A | Toggle animatic mode |
| F | Fit timeline to view |
| Shift+F | Zoom to selection |
| + / − | Timeline zoom |
| Del / Backspace | Delete selected items |
| Ctrl+Z / Ctrl+Y / Ctrl+Shift+Z | Undo / Redo |
| ? | Shortcut overlay |
| Esc | Exit fullscreen / dismiss overlay / clear selection |
| Shift+F10 / Menu | Open the menu of the focused viewport pane |

Gallery and inspect-overlay shortcuts are in
[Assets & Gallery](assets-and-gallery.md#gallery--overlay-shortcuts). The
Reference media editor's are in the **?** overlay.
