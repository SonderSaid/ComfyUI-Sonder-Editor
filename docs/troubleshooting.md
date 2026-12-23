# Troubleshooting

Fixes for problems you might hit while installing Sonder Editor or working with
projects. For a first setup, see [Getting Started](getting-started.md).

## Installation & environment

### Controls show as disabled "Setting" rows

ComfyUI-Custom-Scripts' **Preset Text** extension (`pysssss.PresetText`) can
make exposed Controls appear this way even when their nodes are still in the
workflow. Turn that extension off, or remove ComfyUI-Custom-Scripts, then
reload the page.

### The Editor is blank or shows raw controls after installing through Manager

After Manager finishes restarting ComfyUI, refresh the browser page as well
(`F5` or `Ctrl+R`).

### `torch` / `torchaudio` got reinstalled and GPU stopped working

Stop ComfyUI and restore the PyTorch packages required by your ComfyUI
installation and GPU. Use that installation's Python environment, not a
system Python:

1. For a managed installation, use its installer's repair or dependency
   reinstall procedure.
2. For a manual installation, follow the GPU-specific PyTorch commands in
   [ComfyUI's installation instructions](https://docs.comfy.org/installation/manual_install).
   Reinstall the matching `torch`, `torchvision` and `torchaudio` set together.
3. Restart ComfyUI and check its startup output identifies your GPU rather
   than CPU mode.

### `cv2` import errors after installing another custom node

This pack uses `opencv-python-headless` (no GUI dependencies, correct for a
server). Some other custom nodes install the full `opencv-python` package, and
the two conflict — whichever was installed last wins, and the other's `cv2` can
break. If you hit this, pick one variant for your whole environment (headless is
the safe choice for ComfyUI) and reinstall it so it's the only OpenCV present.

### `ffmpeg` not found / export or decode fails

Install FFmpeg **7.0 or newer** and make sure it's on your `PATH`, then restart
ComfyUI. An older ffmpeg on `PATH` is used before the bundled one, so update it
or remove it from `PATH`.

<a id="logic-nodes"></a>

## Runs and caching

### Sonder Switch runs every branch or reports a selected branch unavailable

Update ComfyUI to **0.40.0 or newer**, then restart it. An older scheduler
can run every connected Switch branch.

If it reports `Selected branch 'itemN' is not available (None)`, update
Sonder Editor too and restart ComfyUI. Keep the existing connections.
If a branch still runs, check whether another active node also consumes it.

### Nodes after the Sonder Editor run again on every take

ComfyUI reuses a node's last result while its inputs don't change, including
nodes fed by the **Sonder Editor** and Sonder bridges. If one runs on every
take anyway, check these in order:

1. ComfyUI was started with `--cache-none`. Remove it.
2. The workflow has more than one **Sonder Editor**. Keep one.
3. An input of the **Sonder Editor**, or a setting on a bridge (such as the
   **Sonder Masks Bridge** `edit_audio`), is wired from another node. Set it on
   the node itself.
4. A bridge sits behind a **Sonder Switch**, **Sonder Cluster** or **Sonder
   Gate** whose `select` or `when` is wired from another node. Set the value on
   the node itself, or take it from a **Sonder Selector**, `has_driver` or
   `has_reference`. A Gate's `when` can also come from a primitive.
5. The workflow has a loop node, or a node from another pack that reads the
   workflow while it runs. The console names it as *a node that edits the
   graph while it runs*. Remove it, or expect the nodes after the Editor to
   run on every take.
6. The ComfyUI console shows `Sonder cache pipeline is unavailable on this
   ComfyUI` or `Editor media cannot be carried by content on this ComfyUI`.
   Update ComfyUI and Sonder Editor.

If none applies, the console names the reason once, in a line starting
`Sonder cache pipeline: nodes after the Sonder Editor rerun`. A line starting
`Sonder cache pipeline failed` means that run fell back to running everything;
report it with the lines that follow.

These nodes always run, and that is expected:

- a node that takes the Editor's `project`, or anything made from it;
- a node fed by a **Sonder Masks Bridge** mask, or by a **Sonder Guides
  Bridge** after its first guide;
- a node from another pack that gets an Editor or bridge value through an
  any-type (`*`) input;
- a node that gets a value through a **Sonder Switch**, **Sonder Cluster** or
  **Sonder Gate** whose other branch comes from a Sonder bridge or from the
  Editor's `project`;
- a node fed by bridge media files that add up to more than 512 MB.

### Generate Text fails with "The model state was released" after wiring its `model_state`

ComfyUI reuses **Generate Text**'s last result while its inputs don't change,
and connecting `model_state` doesn't change them. A result made before you
connected it holds no model state. Change one of **Generate Text**'s inputs, or
use **Unload Models and Execution Cache**, then run again.

### The Sonder Editor renders again with nothing changed

The **Sonder Editor** reuses its last render and audio mix while the part of
the timeline a run uses doesn't change. It renders again when:

- A new take landed on the timeline. Tick **New Takes Start Muted**
  (**Settings** ▸ **Render**) so a take changes nothing until you unmute it.
- ComfyUI dropped the previous result: after a restart, after **Unload Models
  and Execution Cache**, or when ComfyUI frees memory.
- Every node that reads the frames or audio also takes the Editor's `project`.
  Connect at least one node to the frames or audio only.
- A clip or audio item sits on a fractional frame. Move or trim it again so it
  snaps to a whole frame.
- The video files under the run add up to more than 160 MB (512 MB with the
  render cache off), or the audio files to more than 96 MB.
- A cause from the previous section applies, such as `--cache-none` or more
  than one **Sonder Editor**.
- The ComfyUI console shows `the Sonder Editor renders on every run on this
  ComfyUI`. Update ComfyUI and Sonder Editor.

### A run fails with "… changed while this run was reading it"

A Driver, Reference, guide, timeline video or timeline audio file was replaced
while the run was reading it. Run again; a queued job goes back to pending.

### Memory runs higher while the Sonder Editor renders

While the **Sonder Editor** renders, ComfyUI can still hold the previous run's
frames and the results made from them. This happens when the Editor renders on
every run although nothing changed;
[The Sonder Editor renders again with nothing changed](#the-sonder-editor-renders-again-with-nothing-changed)
lists the reasons and their fixes. If no fix there applies, for example
because the video files under the run are over the size limit, start ComfyUI
with `--cache-none`.

If the ComfyUI console shows `the previous run's unused results stay in
memory`, update ComfyUI and Sonder Editor.

## Projects & storage

### An older Sonder version refuses a project saved by a newer one

Update Sonder Editor, then open the project again. Keep the whole project
folder, including `state/`, when moving it.

### "Another ComfyUI server is saving this project"

Another ComfyUI server has the project open and is saving it. Wait a moment
and try again. If the message stays, restart the other server.

If no other server uses the project, turn off **Settings ▸ Server ▸ Share
Projects Between ComfyUI Servers**. If one does, move the project to a local
drive. See
[One project in two ComfyUI servers](editor-basics.md#one-project-in-two-comfyui-servers).

### "This project's stored data could not be read"

1. Close the project on every server.
2. Open the Launcher, right-click the project and choose
   **Check and repair…**.
3. Read what would be lost, then press **Repair**. A copy of `project.json` is
   saved first.

If two ComfyUI servers used the project, see
[One project in two ComfyUI servers](editor-basics.md#one-project-in-two-comfyui-servers)
to keep it from happening again.

### "The server settings file can't be read"

The editor's **Settings ▸ Server** settings live in
`ComfyUI/user/sonder-editor/settings.json`. Fix the file's JSON, or delete it
to turn both settings off, then restart ComfyUI. Until then, external project
links stay off.

### A project won't open, save or extract on Windows

If the error reports a path that is too long, move the project to a
shallower folder or enable
[Windows long-path support](https://learn.microsoft.com/en-us/windows/win32/fileio/maximum-file-path-limitation).
Use a third-party archive tool when Windows **Extract All** fails on long
paths, and extract projects directly into `ComfyUI/output/sonder-projects/`.

### An export says the files were saved but registration could not be confirmed

The message names the exported files' paths inside the project. Press
**Refresh** in the gallery to add them as basic assets, without their
generation details or take placement. On Windows
this is usually the 260-character path limit, which the message calls out when
it can detect it: move or rename the project so its folder path is shorter, or
enable long-path support in Windows, then export again.

### A take's workflow reads *Not embedded* and **Open Source Workflow** is greyed out

A take generated in the Sonder App always reads this way.

A take generated on the canvas on Windows reads this way if an earlier Sonder
version saved it and its prompt held a curly quote, certain accented letters
such as Á, or Cyrillic. Drag the take's file from the project's `media` folder
onto the ComfyUI canvas to open its workflow.

### I can't link a project on another drive or a UNC share

Enable **Settings ▸ Server ▸ Allow External Project Links** first, then use
**Link project folder…** from the project menu and paste the server-visible
path. Local Windows drives use a junction without elevated privileges; UNC
paths need a true symlink, which requires Windows Developer Mode or an elevated
ComfyUI process. Don't change the setting while a render or Save Bridge job is
running. The Launcher's **New project → Link existing** does the same and
shows the project before you link it.

### Link project folder and the external links switch are greyed out

Both work only in a browser on the ComfyUI machine itself. From another
computer, through a reverse proxy, or on a headless server, either open the
editor on that machine, or stop ComfyUI and set
`"allow_external_project_links": true` in `ComfyUI/user/sonder-editor/settings.json`,
then link the folder by creating a junction or symlink to it inside the
Sonder projects folder. Turning links off and unlinking work from anywhere.

## Sonder App

### Install in Settings → Sonder App is refused or doesn't finish

Install adds `comfy-sdk` and `comfy-api-proxy` at pinned versions to ComfyUI's
own Python. What each message means:

- **"Install and Uninstall work only in a browser on the ComfyUI machine."**:
  they work only in a browser on the computer running ComfyUI, opened at `127.0.0.1` or
  `localhost` and not through a reverse proxy or tunnel. Other browsers can see
  the status but not change it.
- **"pip isn't available in ComfyUI's Python"**: run one of the two commands
  shown (pip or uv) yourself; they target ComfyUI's interpreter.
- **"… is already installed, and the Sonder App needs …"**: another version of
  that package is installed, and Install only adds the exact pinned versions.
  Any `comfy-sdk` 0.4.x and `comfy-api-proxy` 0.1.x already work, so if yours is
  in that range, install only the missing package by hand. Otherwise update it
  yourself if nothing else needs that version.
- **"Installing would change packages ComfyUI already has"**: the packages
  would upgrade or downgrade something ComfyUI uses, so Sonder stopped. Install
  them by hand only if you accept that change.
- **"pip couldn't plan the install."**, **"pip couldn't install the
  packages."** or **"pip finished, but the installed versions don't match"**:
  the detail below shows pip's own error, often a network problem or no package
  build for this Python. Fix that and run Install again, or install by hand.
- **"An install didn't finish"**: ComfyUI stopped during an install. Run Install
  again, or use the command shown.
- **Still running after ten minutes**: pip is slow or waiting on the network.
  It can't be stopped from the editor; it finishes or fails on its own.

Uninstall removes only the packages Sonder installed, still at the version it
installed, and only if nothing else needs them. Dependencies it added are kept
and listed. It refuses while Sonder App takes are still generating (it waits up
to 30 seconds for them first): wait for them or cancel them, then uninstall. A
package that was already loaded stays in memory until ComfyUI restarts.

<a id="generate-says-the-sonder-app-couldnt-connect-to-comfyui"></a>

<a id="the-sonder-app-says-jobs-are-paused"></a>

### The Sonder App says "Jobs are paused" or "Generate isn't possible right now"

The notice gives the reason. Fix it, then click **Generate** or **Resume** again:

- **"Generate needs ComfyUI 0.42 or newer."**: update ComfyUI.
- **"Sonder App does not support ComfyUI over HTTPS yet."**: ComfyUI was started
  with `--tls-keyfile`/`--tls-certfile`. Start it without them to use the
  Sonder App.
- **"Another node pack replaced ComfyUI's queue, so Sonder can't send jobs."**:
  disable node packs one at a time, restarting ComfyUI each time, until
  **Generate** works.
- **"Sonder couldn't reach ComfyUI to send the next job."** or **"ComfyUI didn't
  take the next job."**: check the window where ComfyUI runs for an error. A
  login or proxy pack that also guards ComfyUI's own address (`127.0.0.1`) stops
  jobs too.
- **"The project folders of the waiting jobs can't be read."**: reconnect the
  drive, or give the project folder its old name back.
- **"Another ComfyUI server on this port is using the job list."**: a ComfyUI you
  started earlier is still running. Close it.
- **"There are too many failed jobs."**: click **Jobs**, beside **Generate**, then
  **Clear Failed**, and click it again to confirm.
- **"Sonder can't save the job list."**: check that ComfyUI's user folder can be
  written and its drive has free space.

<a id="generate-says-comfyui-didnt-accept-the-run"></a>

### Generate says "ComfyUI can't run these settings"

ComfyUI refused the workflow before running it. The message names what it
refused, usually a sampler or scheduler this ComfyUI doesn't have. With some
node packs installed the job is refused only when its turn comes, and says
"ComfyUI didn't accept this job."

- **LTX 2.5 Edit & VFX or Refine & Upscale:** install RES4LYF, even if the
  Launcher reads **Ready**
  ([Install Models and Node Packs](sonder-app-setup.md#ltx-25-edit--vfx)).
- **Any other workflow:** install the node pack that provides that value, or
  choose another value in **Controls**. If the message names nothing you can
  change in **Controls**, the window where ComfyUI runs names the node and
  setting.

### The Launcher says *Missing node packs*

The workflow's current Modes use nodes this ComfyUI doesn't have. You can
still click **Open** and choose other Modes. For a supplied workflow under
**Starters**, install the packs with
[Install Models and Node Packs](sonder-app-setup.md#the-steps). For your own
workflow:

1. Find the workflow's canvas file: the `.json` shipped next to the API file
   you imported.
2. Open the ComfyUI page in your browser and drag that file onto it.
3. A message such as **2 issues found** appears at the top right. Click
   **View details**. The **Workflow Overview** panel opens on its **Issues**
   tab.
4. Click **Install All**, or **Install** beside each pack. Pack names there
   can differ slightly from the Launcher's.
5. Restart ComfyUI when asked, then reload the Launcher page. The choices that
   needed them are no longer greyed out.

A pack the Launcher names as **no known pack**, or the **Issues** tab lists
as **Unknown pack** with no **Install** button, is one ComfyUI-Manager can't
match to that node.
Search its node name on [registry.comfy.org](https://registry.comfy.org) or
ask the workflow's author.

If you have only the API file, or your ComfyUI runs without ComfyUI-Manager
(no **Install** buttons appear), install each listed pack by hand, following
that pack's own instructions, then restart ComfyUI. To see pack names instead of
node names, start ComfyUI with its `--enable-manager` option and reload the
Launcher.

Models are checked only for nodes that are installed. After the packs are in,
select the workflow again: their loaders may list more missing models.

A workflow that reads, for example, **3 models missing** lists each file and
its place when you select it. Follow
[Install Models and Node Packs](sonder-app-setup.md#the-steps). A file listed
with **folder unknown** belongs to a loader Sonder can't place; check the
node's own documentation.

### The Launcher shortcut stopped working after changing the port

Copy **Sonder Launcher.url** again from your Sonder projects folder
(`ComfyUI/output/sonder-projects/` unless you changed it). Sonder updates that
file to the new port each time ComfyUI starts; copies made earlier keep the old
address.

## Playback

### A clip shows a proxy notice ("Proxy queued", "No proxy yet"…) instead of its picture

Your browser can't play that video's format, and its
[proxy](assets-and-gallery.md#proxies) isn't ready yet.

- To make it now: select the video in the gallery and click **Build now**
  under the notice in the inspector, or right-click it and choose **Build
  Proxy Now**.
- **Building proxy…**: wait.
- **Proxy queued**: wait, or build it now as above.
- **Proxy waiting for ComfyUI**: proxies build once ComfyUI has been idle for
  30 seconds. To build them while you generate, set **Settings ▸ Proxies ▸
  Build Proxies** to **Right away**.
- **No proxy yet**: the project is set to **Only when I ask**, or its proxy was
  deleted. Build it as above.
- **Proxy failed**: right-click the video and choose **Build Proxy Now** to try
  again. If it fails again, check the ComfyUI console for an `ffmpeg` error
  (see [`ffmpeg` not found](#ffmpeg-not-found--export-or-decode-fails)).

### Video does not play in the editor when ComfyUI runs with `--disable-api-nodes`

Update ComfyUI to **0.40.0 or newer** and restart it; there the option is called
`--offline` and video plays. On an older ComfyUI, start it without the
option. If the browser console still reports a `media-src` policy violation,
check the policy added by your proxy or another extension; it must allow
`blob:` media.
