# Sonder App

The Sonder App runs exported ComfyUI workflows from a page of its own.

When you click **Generate**, Sonder combines the workflow's API JSON with your
current editor and Controls settings into a [job](#jobs), and sends it to your
running ComfyUI, which executes the workflow using its installed nodes and
models. **Sonder Save Video** or **Sonder Save Bridge** returns the results to
your project.

The canvas is where you build and wire the workflow. Once exported and
imported, the app provides its working interface: the timeline, Controls,
Modes and viewport Views.

Its **Launcher** lists your projects and workflows and opens the editor on
the pair you choose, with **Generate** (1–8 takes per click) beside **+ Queue**.

The app is optional: the editor and every node work without it.

![The Sonder App Launcher: the three supplied workflows under Starters on the left, with LTX 2.5 Edit & VFX selected, Ready, and showing its description and Controls, and five project cards on the right after a New project card, with Kid Warrior selected](images/sonder-app-launcher.webp)
<p align="center"><em>The Launcher: pick a workflow on the left and a project
on the right, then click <strong>Open</strong>.</em></p>

https://github.com/user-attachments/assets/6740db96-dc0f-438b-9512-52261e1405af

## Set it up

Do this once, in a browser on the ComfyUI machine. **Generate** needs ComfyUI
0.42.0 or newer.

1. On the ComfyUI canvas, double-click an empty spot, type **Sonder Editor** and
   pick it. On its card, create a project (or pick one), then click **Open
   Editor**.
2. Open **Settings**: the **⚙** at the right end of the toolbar just above the
   timeline, next to **?**. Scroll to the bottom; **Sonder App (experimental)**
   is the last section.
3. Click **Install**. It adds two packages, `comfy-sdk` 0.4.0 and
   `comfy-api-proxy` 0.1.6, to ComfyUI's Python. No restart is needed. If
   either is already installed at another version, or installing would change
   a package ComfyUI already has, it stops and says why; see
   [Troubleshooting](troubleshooting.md#install-in-settings--sonder-app-is-refused-or-doesnt-finish).

## Open the Launcher

- In **Settings ▸ Sonder App (experimental)**, click **Open Launcher**.
- Or open `http://127.0.0.1:<port>/sonder-editor/app`, with your ComfyUI port.
- On Windows, Install saves a **Sonder Launcher.url** shortcut in your Sonder
  projects folder (`ComfyUI/output/sonder-projects/` unless you changed it).
  Copy it to your Desktop, or anywhere else, to open the Launcher from there
  while ComfyUI runs. On macOS and Linux, bookmark the Launcher page instead.
- **Show Launcher Button In The Editor**, in the same Settings section, adds a
  Launcher button beside **⚙**.

## Choose a workflow

Choose a supplied workflow under **Starters** in the Launcher, or import your
own. See **[Sonder App Workflows](sonder-app-workflows.md)** for an introduction
to **LTX 2.5 Edit & VFX**, **LTX 2.5 Refine & Upscale**, and **MiniMax H3 — References & Swaps**.
Before a workflow's first run, install what it needs: follow
[Install Models and Node Packs](sonder-app-setup.md).

<a id="import-a-workflow"></a>

## Use your own workflow

Prepare your workflow on the ComfyUI canvas before exporting it.

1. **Connect your workflow to the editor.** Use exactly one **Sonder Editor**
   node. Connect the outputs your workflow needs—such as frames, prompts,
   sound, dimensions and frame count—to your generation nodes. See
   [Wiring your graph](generating.md#wiring-your-graph).
2. **Return results to your project.** Add **Sonder Save Video** or **Sonder
   Save Bridge**. Connect its `project` input to the Editor's `project` output,
   passing through other project-carrying nodes such as **Sonder Metadata
   Collector** if needed.
3. **Add outputs you want to inspect.** Connect output nodes such as **Preview
   Image** or **Sonder Preview Video** to useful intermediate results—for
   example, a mask, processed Driver or first-pass video. In the editor, open
   a viewport pane's source menu and choose **Add output…** to show one. See
   [Output Views](generating.md#output-views).
4. **Prepare branches you want to switch together.** Put their nodes in a
   canvas group or subgraph. Open the editor's **Controls** tab, click
   **Manage → + Setting**, and add the group or subgraph's **Enabled / Muted /
   Bypassed** switch. Create these switches before exporting. See
   [Switch nodes and groups](controls.md#switch-nodes-and-groups-on-and-off).
5. **Prepare the settings people will use.** In **Controls → Manage**, expose
   useful settings, give them clear names, and optionally add Modes and short
   notes. You can also name your Views and set their timing. See
   [Manage](controls.md#manage).
6. **Enable everything the app will need.** Before exporting, enable all
   required nodes, preview outputs and their parent subgraphs. **Export
   (API)** leaves out muted or bypassed nodes. If your normal setup turns
   branches off, save those combinations as Mode choices first.
7. **Export and import.** Save the canvas workflow, then choose ComfyUI's
   **Export (API)**. In the Launcher, click **Import…** in the Workflows area,
   or drop the API file there.

You can add or edit settings, Modes, notes and Views in the app afterward.
The underlying nodes and the switches that control branches must be prepared
on the canvas.

To install the node packs and model files a workflow needs, follow
[Install Models and Node Packs](sonder-app-setup.md#the-steps).

## Generate

1. In the Launcher, click **New project** in the project grid for an empty
   project (enter **Project name**, then **Create** or **Create and open**), or
   select an existing project.
2. Select the project **first**, then the workflow: selecting a project can
   bring back the workflow it last used.
3. Click **Open** in the bottom bar.
4. Prepare your media and prompts, then set **In / Out** above the timeline.
   Follow the workflow's notes in **Controls**, or the
   [Sonder App Workflows](sonder-app-workflows.md) instructions. For editor
   gestures, see [Make a first take](getting-started.md#make-a-first-take).
5. In **Controls**, check the required inputs and choose any Modes you need.
6. Leave the take count beside **Generate** at **×1** for a first test,
   then click **Generate**. **+ Queue** adds the job to the Render Queue
   instead.

If you [leave before your edits are saved](editor-basics.md#fullscreen), a
**Generate** still waiting for them is canceled.

Start with a short selection. For a personal workflow, check that the
result returns to the project and that its picture, sound and dimensions
match your intended setup.

<a id="the-local-connection"></a>

## Jobs

Each take you generate is a job. Jobs run one at a time, in the order you added
them, and you can click **Generate** again while others wait.

- You can keep editing: a job uses
  [the timeline as it was when you clicked](generating.md#whats-frozen-vs-what-stays-live),
  with the workflow, Controls and seed of that moment.
- If a job fails, the next one still runs.
- **Exit** leaves the jobs running. The Launcher says how many are left; open the
  project again to see each one's progress.

Click **Jobs**, beside **Generate** or at the top right of the Launcher, to see
the jobs of all your projects:

- To change the order, drag a waiting job by the dots on its left. **Run Next**
  puts it first.
- **✕** removes a waiting job, or cancels the running one.
- **Pause** starts no more jobs; the running one still finishes. **Resume**
  goes on.
- **Cancel All** cancels the running and waiting jobs of every project. Click it
  again to confirm.

A job that failed stays under **Failed** with the reason. Fix the cause, for
example a missing model, then click **Run Again**. It runs with the timeline,
Controls and seed it had. To change those, click **Generate** instead and remove
the failed job with **✕**.

Waiting jobs survive closing ComfyUI. To go on with them:

1. Start ComfyUI again, on the same port.
2. Open the Launcher.
3. Click **Resume** in the notice that says how many jobs are waiting. To remove
   or reorder some first, click **Open Jobs**. The job that was interrupted starts
   over, first.

If you had paused the jobs yourself, there is no notice: click **Jobs**, then
**Resume**.

If the jobs pause by themselves, a notice says why. Fix that, then click
**Resume**; see
[Troubleshooting](troubleshooting.md#the-sonder-app-says-jobs-are-paused).

## Use Controls and Views

Open **Controls** in the editor's left sidebar to change workflow settings.
Choose your **Modes** first, then adjust individual values.

To inspect an output, open the source menu at the top of a viewport pane and
choose its View. A mask or processed-video View can have its own **Run**
button, which runs that output's branch. Sampling previews update while
generation runs. Right-click a View pane to keep its output in the gallery
([Keeping an output](generating.md#keeping-an-output)), or to place, save or
copy its frame ([Frames from a pane](generating.md#frames-from-a-pane)).

See [Controls](controls.md) and [Output Views](generating.md#output-views)
for the full instructions. The **Workflow** menu at the top of Controls
[switches workflows in place](controls.md#in-the-sonder-app).

## Takes made in the app

The app sends ComfyUI the workflow's API form, without the canvas workflow, so:

- a take's details say the workflow is **Not embedded**, and **Open Source
  Workflow** is unavailable for it;
- **Sonder Metadata Collector** sections are titled by their wired label, or the
  node's type, and a value from inside a subgraph is listed under the inner
  node.

**Controls at run** is still recorded, with the app's labels, groups and seed
modes.
