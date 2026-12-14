# Changelog

All notable changes to **ComfyUI-Sonder-Editor** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Each release section is dated `YYYY-MM-DD`. Add new entries under `[Unreleased]`
as you work; on release, rename that heading to the new version + date and start
a fresh `[Unreleased]` block.

## [Unreleased]

### Added
- A notice when another editor changes the prompts of the scene you have open, naming the sections and what changed (text, chips, mute, exceptions, timing).
- Writing **Apply**, and applying a prompt template or history entry, now names the changes made in another window that it replaced, so you can find them and Undo. Apply still replaces the sections as before.
- A notice when a run includes, or may include, changes saved after you pressed **Run** (or **Generate**). It says whether they came from another window, the Sonder App, another program, a project repair or your own later edit. Only the page you pressed it on shows the notice.

### Fixed
- Exit and Force Release now wait for **Add Frame to Guides** to finish, so the guide reaches your next Run.
- **Exit** now says what it is waiting for on every surface (canvas, mounted tab and Sonder App): after half a second, *Saving N edit(s) before closing…* with **Leave anyway**, instead of a silent wait that a save that never answers could make endless. An edit left that way and then not saved is reported once.
- An editor that is still loading its scene now says so: the scene name reads *Loading…*, the viewer *Loading scene…* and the gallery *Loading assets…*, and the timeline, its toolbar, the scene switcher and **+ Scene** wait, dimmed, until the scene arrives. Before, the fields showed default values for several seconds on a slow disk (Frames 241, for example), and an edit typed there was silently dropped. Keys pressed in that time no longer reach the ComfyUI graph behind the editor. If the scene can't be read, the editor tries twice more, then shows *Could not load the scene.* with **Retry**; Exit works throughout.
- Leaving a clip, audio or Reference **Start** field saves its value. Guide **Frame** and **Strength** save together. Replacing another guide requires Enter or Apply.
- **Attach** keeps the selected prompt section when another window inserts a section or makes an unrelated edit. Renaming different prompt identities in separate windows also works in older projects.
- A save refused because the project changed in another window now says *The project changed elsewhere before this could be saved. Try again.* Before, some notices showed the code `project_version_conflict`, as the notice or as its detail.
- A Run (or **Generate**) waiting for edits to save now says what it waits for, for example *Waiting for the media sync to save* while a project is still opening, or *Waiting for 2 prompt edits to save*.
- The Editor node on the canvas no longer shows a line while a Run waits for edits to save, which clipped the node and left a blank area. The run notification shows the wait instead, including while it waits for a mounted editor tab and while the run keeps its copy of the project.
- A Mount in Tab tab released while its Run still waited for the canvas now says *The Run you pressed here was not started.* A Run the canvas had already started still renders, and its tab does not say this.
- After a run whose Save Bridge saved to a new folder, the Target Folder list of every Save Bridge on that project shows the folder the first time you open it.
- A trim that doesn't save puts the edge back where the project has it, for a clip, an audio track, a prompt section or a Reference item. Before, the edge stayed where you dragged it until the editor next read the project. With no connection, the first trim returns once the editor has checked whether it saved (up to 15 seconds), and later ones at once. A trim refused for a reason, such as a lane another window locked, says that reason once.
- Edits made one after another with no connection (a trim, a scene's duration) each go back as they fail, instead of staying on screen until the connection returns.
- A run waiting in ComfyUI's queue now keeps its own copy of your project, taken as soon as the edits made before you pressed Run have saved, and renders that copy plus the takes that landed since. Before, edits made while it waited (a prompt changed, a clip moved) ended up in its render. This covers the canvas and the Sonder App when the Sonder Editor's project is chosen in its menu; a project that comes from a link is copied when the run starts. If Sonder can't keep the run's copy, the run stops with an error saying so instead of rendering the project as it is now.
- An edit made right after pressing Run (or **Generate** in the Sonder App) is no longer in that run's render. Before, an edit made while edits from before the click were still saving could save first and end up in the run. Such an edit now stays on screen as saving until the run has kept its copy of the project, usually a few hundredths of a second and at most a minute, then saves as usual. Closing or reloading the page while one waits asks first.
- **+ Queue**, **+ Batch** and queuing prompt sections now add exactly what the editor showed when you clicked. Before, an edit still saving at the click (a prompt typed, a resolution or Reference threshold changed) could be missing from the job, and an edit made right after the click could end up in it. The row appears at once and the job is stored once the earlier edits have saved; edits made after the click save right after it. If an earlier edit is not saved, nothing is queued and a notice names it, for example *Not queued: Scene resolution was not saved*. Deleting a row that is still waiting cancels it.
- A workflow with two Sonder Editor nodes taking Render Queue jobs from the same project now renders two different jobs. Before, the second Editor took back the job the first had just started, so one job rendered twice and the next stayed pending.
- A Run pressed right after an edit in the Sonder Editor now renders that edit. Before, a prompt typed, a clip moved or any other edit still saving when you pressed Run (or Ctrl+Enter) could be missing from the render. The job is queued at once (unless a Controls change is still applying, see below); the Sonder Editor node waits for the edits made before the click to save, showing *Waiting for N edits to save*, and reads none made after. An edit that fails to save stops the run with an error naming it, instead of rendering without it. This covers the canvas: the fullscreen editor, the node card and View pane runs.
- A Run pressed right after changing a Controls value, seed or Mode now uses the new value. Before, a change still applying when you pressed Run could be missing from the run. If the change takes a moment, a notice says *Waiting for a Controls change to apply* and offers **Cancel Run**; a change that can't be applied stops the run and says so. Seeds advance exactly as ComfyUI's own *control before/after generate* setting says.
- In the Sonder App, **Generate** clicked right after an edit now uses it: a prompt typed, a clip moved, a Controls value or a Mode. Before, an edit still saving when you clicked could be missing from the take. Generate is now sent at once and waits for the edits made before the click, showing *Waiting for N edits to save*; **Cancel all** stops it before anything is queued, and an edit that can't be saved stops it and says which. **Exit** waits the same way, with *Saving N edits before closing…* and **Leave anyway**; after Leave anyway the Launcher names any edit that may not have saved.
- A Mount in Tab tab stops editing once it is released, by **Force Release** on the card or after 30 minutes without a connection. Before, its editor stayed live behind the notice and could still change the project.
- A Mount in Tab tab stays with the workflow it was opened from. Before, two workflows opened from the same file shared one editor tab, so the tab could drive the wrong workflow and its values could end up in the other one's Run.
- Closing the ComfyUI tab and opening ComfyUI again reconnects a Mount in Tab tab by itself. Before, the tab stayed *Canvas not connected* until it was closed. When the card can't tell which tab is its own, it offers **Reconnect it**, or **Reconnect** and the workflow's name for each of several tabs.
- A Run on the ComfyUI page now uses the edits made in its Mount in Tab tab before you pressed it. Before, a prompt typed or a clip moved in the tab and still saving could be missing from the render.
- In a Mount in Tab tab, a View pane's **Run** now uses the edits, Controls changes and scene made in the tab before you pressed it. It waits for the canvas with no time limit, says what it is waiting for, and can be canceled until the canvas starts it.
- Reloading the ComfyUI page while a Mount in Tab tab is open keeps the tab's scene, selection and other editor values on the canvas, so the next Run uses them. Before, the reloaded workflow's saved values could replace them.
- Two quick changes to a scene's duration or resolution that both fail no longer leave the timeline showing a value the project does not have.
- A refused Writing Apply, role change or prompt edit puts the timeline back to what the project holds, even with no connection, or refreshes from the project when another change to it is still saving. When the editor can't tell whether a scene duration, resolution, role change or Writing Apply saved, it says so and checks the project.
- Editing, renaming or deleting a prompt identity, or undoing that, no longer drops changes another window made to other identities in the meantime.
- **Empty Trash** deletes only the assets you confirmed. If another window trashed something after you confirmed, it asks again instead of deleting that too. The confirmation now counts assets the gallery filter hides, and Empty Trash no longer refuses to run while a filter hides some of Trash.
- Deleting a folder moves only the assets the dialog showed to Trash, and asks again if the folder gained assets in the meantime. A folder delete that crossed a save from another window no longer silently does nothing: it tries again, and says so if it still can't.
- The automatic Trash cleanup that runs when the gallery refreshes deletes an asset's file only after the project has saved its removal. An asset restored at the same moment keeps its file, instead of coming back with its media gone.
- Deleting a Reference or one of its members no longer removes member changes, placements or Subject sources added in another window after you confirmed. The delete is refused and the Library and timeline refresh, so you can delete again with what's there now.
- Deleting or renaming one of two identical saved selections acts on the one you clicked, or is refused if the list changed in the meantime. A rename that fails now says so.
- A project whose `project.json` has no saved version (edited by hand or by another tool) can be edited again: the first change gives it a version. Before, its edits were refused or saved without checking for changes made elsewhere.
- Favorites, names, folders, Trash and Restore, new scenes, saved selections and project settings no longer drop a change saved at the same moment by another window, another ComfyUI server or a tool, such as a take landing. In 0.9.4 they still could.
- Restoring an asset that another window already restored leaves it where it is now, instead of moving it out of its folder to Root.
- Moving a selection that includes assets in Trash to a folder keeps those assets in Trash and makes **Restore** put them in that folder. Before, the move was lost when they were restored.
- **Add Frame to Guides** no longer leaves an image in Media that the gallery doesn't list when it fails, and no longer adds the frame twice when the first attempt fails while the gallery refreshes: it says the frame was not added, so you can try again.
- A window still open on a project's old model template no longer writes that template's frame, size or audio grid back after another window switches the template.
- Opening a project that uses a custom model template from another browser no longer clears the project's frame and size grids.
- The editor now shows a change made in another window, in the Mount in Tab page or by another Editor node for the same project, even when it had just read the project itself. Before, such a change could stay hidden until you reloaded.
- A slow save of your own no longer reloads the whole editor when it finishes. A favorite set just before Exit now shows when you open the editor again.
- Lane edits made while another window, or a take that just landed, had changed the lanes no longer act on the wrong lane. A drop, a drag to another lane, **Add Lane**, a lane delete, **Consolidate** or **Move to New Lane** aimed at a lane that has changed is refused with a notice, and the timeline shows the lanes as they are now. Before, it landed on, moved items to, or deleted whichever lane had taken that number.
- **Delete Lane and Items** deletes only the items its confirmation counted. If another window added an item to the lane meanwhile, nothing is deleted.
- A ruler drop that failed while the connection was down no longer leaves extra lanes on the timeline after the connection returns, and the next drop can no longer save them.
- Edits made right after another window's change no longer fail or vanish without a word. This covers creating a scene, saving a selection, moving assets or creating and renaming folders, **Add Frame to Guides**, and favorites, Trash, Restore and folders in the canvas gallery. Before, some of these did nothing and others said they failed.
- **Delete Permanently** no longer deletes an asset that another window restored meanwhile. It is kept, and the gallery says so. An asset now used somewhere the confirmation did not show is kept too, even if it is used in as many places as before: the gallery names the new uses and asks once more.
- An asset in Trash from a folder you then renamed restores into the renamed folder, instead of bringing back the old name.
- A run's notification now says what its save did. A run that only added files to the Asset Gallery (a Save Bridge, Save Video in Video mode, a PNG sequence) reads **Saved to Asset Gallery** instead of **Take landed on the timeline**. A run that placed a take and also saved files beside it adds *Also saved N to the Asset Gallery*. A View pane's **Run** that places a take now reads **Take landed on the timeline** instead of **Output ready**. The Sonder App reads the same way.
- **Mount in Tab** no longer warns that the editor tab did not claim the session when the tab is simply slow to open: the tab takes over before it loads the project, and the canvas waits as long as the tab can still take over (30 s). If you close the tab before it takes over, the button comes back at once, without the warning. The mounted tab and the Sonder App also open sooner.
- Editing a clip you just dropped, before its save finishes, no longer fails with *Clip not found*. A dropped video and its audio are linked from the moment they appear.
- A selected prompt section stays selected when sections before it are added or removed, including by Undo or another window, so a mute, delete, move or split acts on the section you chose. If that section was deleted meanwhile, the edit is not sent and the editor says so.
- Muting or moving half of a linked clip you just split now mutes or moves its partner too.
- Editing a prompt's text, Context or attached References no longer fails because another window changed its timing.
- Attaching a Reference to a prompt section lands on the section you picked, even if another window adds or removes a section while the dialog is open.
- Dropping a video whose audio can't be used (shorter than one frame, or gone from the file) places the video alone and says so, instead of leaving an empty audio lane. Dropping only such a video's audio is refused with a message instead of an error.
- A drop or take restore that fails no longer leaves an extracted audio file in Media for the next media sync to turn into an asset. A WAV already in Media under a video's name is no longer taken for that video's audio: the audio is extracted again under a new name.
- A timeline edit whose reply is lost, for example to a dropped connection, keeps its Undo step when it saved. When the editor can't tell whether it saved (for example after a server restart), it says so once and refreshes the timeline from the project.
- Undo after creating a prompt format removes only that format. Before, it also removed formats created in another window since. When such an Undo is refused, for example because a scene now uses the format, pressing Undo again skips it.
- Switching scenes (**‹ ›** or the scene list), creating a scene, duplicating or deleting the scene you are on, or changing the prompt format or attaching in Prompt Management while an Undo, Redo or save is still running now waits and runs when it finishes, in the order you pressed, instead of asking you to try again. A notice says what is waiting; **Stay here** cancels a waiting switch, and a switch still waiting after a minute is cancelled with a notice. Delete still asks for confirmation when you click it. A format change or Attach whose scene changed before it could run, including one confirmed in a dialog opened on the previous scene, is cancelled with a notice instead of applying to the scene now shown.
- Loading a workflow with several Save Bridge nodes no longer sends a flood of folder-list requests, which on a large project could stall the editor, a Run and ComfyUI's own requests for minutes. All Save Bridges on a project now share one request.

### Changed
- In **Manage** → **Modes**, the choice or category you are editing is highlighted, each Control ticked **In this choice** is shaded as you tick it, and the choice's details sit on their own panel.
- Opening Inspect, from the gallery, a Reference or a View pane, pauses timeline playback on the frame it was showing, instead of letting it play and sound underneath.
- An editor page left open across a pack update is told to reload before its next lane, guide or prompt-section edit, instead of sending an edit the server can no longer check.
- Moving several assets to a folder shows them there at once, without *Refreshing assets…*.
- The canvas gallery saves favorites, names, folders, Trash and Restore without reloading its whole list after each one, so a second favorite right after the first is no longer held up.
- Permanent deletes through the REST API now need the uses their confirmation showed, by key (`confirmed_usage_keys`, each usage row's `usage_key`; an empty list for an unused asset). A request without them is refused and deletes nothing.

### Removed
- The per-item REST routes for updating and splitting clips and audio tracks, adding and updating guides and prompt sections, and updating a scene, and the server-path form of asset import and replace. The editor never used them; use the scene mutations endpoint, which checks the target's identity, and the multipart upload.
- The scene mutations endpoint's whole-array lane settings operation (`update_lane_configs`) and lane counts in a scene update. The editor never sent them; lane settings are written one lane at a time and lanes are added with `set_lane_count`.
- The `DELETE /queue` and `DELETE /queue/{job_id}` routes. Use the queue mutations endpoint's `clear_completed`, `clear_all` and `delete_job` operations, as the editor now does everywhere.

## [0.9.4] - 2026-11-26

### Added
- **Settings ▸ Server ▸ Share Projects Between ComfyUI Servers**, off by default, for running two ComfyUI servers on the same projects.
- **Check and repair…** in the Launcher's project menu finds missing or damaged stored parts of a project that won't open, says what a repair would lose, and repairs it after saving a copy of `project.json`.

### Fixed
- A choice in **Modes** that sets a whole group to **Enabled**, **Muted** or **Bypassed** now sets every node in the group when you click it, including nodes added after you made the choice. Choices made with earlier versions do this too. A choice that sets the group's nodes differently is greyed out after a node joins or leaves the group, until you update it.
- Changing a setting, a seed's mode or a node switch in Controls, or clicking a choice in **Modes**, right after another change such as the Editor's FPS now saves both. Before, Mount in Tab and fullscreen could refuse it with *The workflow changed*. It is refused only when the same setting or switch was changed elsewhere, or now sets a different input or different nodes, and the row or notice says which. A save that takes more than five seconds shows **Still saving…** and still lands, instead of reporting that it failed.
- Two ComfyUI servers can have the same project open, for example two servers generating takes for different scenes. Turn on **Settings ▸ Server ▸ Share Projects Between ComfyUI Servers** (off by default) in every server that opens it. It needs a drive that supports file locks, which is any local drive. Then:
  - Their saves no longer break the project, and an edit made from an older version is refused instead of overwriting the other server's save. Before, the project could stop opening, with the message that its stored data could not be read. A server with the setting off, or with 0.9.3 or older, doesn't take part.
  - A take that finishes while the other server is saving waits for it.
  - If the other server doesn't let go, the save says *Another ComfyUI server is saving this project. Try again in a moment.*
- Undo and Redo reverse only your own edit:
  - A take that landed around the edit, or another server's change, is no longer removed along with it. Redo no longer hides such a take until it finishes.
  - Undo of the first text in a prompt channel removes the text, and Redo brings it back. Before, the text stayed and Redo was refused. The same goes for a Writing **Apply** that creates Subjects.
  - A Reference item or member you deleted from the Library is not brought back by an older step; a notice says what was left out.
  - A lane you added, removed or moved can be undone and redone after a take lands: your lane and its clips come back where they were, and the take keeps its own lane. Before, the step was refused and blocked the ones before it, or put your clip on the take's lane. It is still refused while something else is on the lane it would remove.
- A step that Undo or Redo refuses because the scene changed elsewhere no longer blocks the steps under it: press again and, if it is still refused, it is skipped and the next press goes on.
- A lane edit made right after Undo is no longer dropped, and a lane removal can no longer reach a take's lane, when a take the editor had not shown yet landed meanwhile.
- A lane's name, lock or visibility never lands on another lane when lanes changed meanwhile, including a rename left open, and a take that lands while it saves no longer undoes it.
- Locking, renaming or hiding a lane changes only that: it no longer fixes the lane's automatic colour, or puts back a lock or name changed elsewhere.
- Undo and Redo show the *Waiting* notice only when they are still not on the timeline after a moment, instead of on every press. One that is applying but not yet drawn says *Undoing* or *Redoing*.
- A queue run that fails keeps its own error when the job could not be marked failed.

### Changed
- A server with **Share Projects Between ComfyUI Servers** on keeps an empty `project.lock` file in each project folder it saves; it can stay there after the setting is turned off. Stored details a project no longer uses are removed when you next use the project after a day, instead of within a minute.
- Favorites, names and folders still save without the version check: one set at the moment a take lands can drop it from the project, with one server or two.

## [0.9.3] - 2026-11-23

### Fixed
- On Firefox 159, typing in a long, wrapped prompt no longer saves it shorter or drops a final `@mention`.
- When prompt saves are slow, text saved while an earlier save of the same field is still sending is no longer lost:
  - Switching, adding, duplicating or deleting a scene asks you to finish saving first. Before, switching dropped the text with no message.
  - **Exit** waits for the save and shows *Saving prompt text before closing…*. Before, reopening the editor showed the old text.
  - **+ Queue**, **+ Batch** and **Queue Prompt Sections** wait for the save, so the job gets the new text. It keeps the range from when you clicked.
- One **Save** in the prompt bar sends once. Text the server refused is sent again only after you change it, or press **Save** or **Retry**.
- A prompt save that can't be sent, because its scene is no longer open or its lane is locked, now says so instead of doing nothing.
- Edits with the selection or text cursor on an `@mention`:
  - **Delete**, **Backspace**, **Enter** and paste change only what is selected or beside the cursor. In some positions they could also remove text or a chip beyond the mention.
  - A Writing aid wraps a selection that ends on a mention, instead of inserting in front of it.

## [0.9.2] - 2026-11-23

### Added
- **Inspect** on a View pane opens its output or sampling preview fullscreen in the gallery's inspect overlay, and **Compare** puts it beside another View pane showing the same kind of media. A sampling preview keeps following its sampler; an output stays the one you opened. Nothing is added to the project.
- **Sampling previews** in a pane's source menu lists RES4LYF's ClownsharKSampler, SharkSampler, Chainsamplers and BongSampler before their first run.
- With a chip selected in a prompt field, typing, pasting or inserting from **Shift+F10** continues right after it; **Enter** and **Space** still open it. The editor's shortcut list (**?**) shows the keys a selected chip answers to.

### Fixed
- Chips in prompt fields:
  - Clicking right of a chip that ends its line puts the cursor after the chip. In Firefox it landed in front; in any browser it could when the chip's name wraps.
  - A drag that starts on a chip leaves a text cursor where you let go. Before, typing did nothing and **Save** had nothing to save.
  - Pasting with a chip selected no longer puts the text at the start of the prompt.
  - After **←** or **→** on a selected chip, or closing a chip's settings, you can type on beside it.
  - While a chip's settings are open, **Delete** and other editing keys on that chip no longer change the prompt behind them.
- Writing in Prompt Management:
  - **New Subject…** from the right-click or **Shift+F10** **Attach**, and a Vocal event's new speaker from **Insert at cursor**, are created on **Apply**. Before, Apply stored the chip without its Subject.
  - A chip waiting for its new Subject shows the Subject's name, and **Ctrl+Z**, **Ctrl+Y** or cutting and pasting it no longer lose the Subject.
  - A chip added with a block's **+ Attach** while the draft was still updating is no longer left out of its section.
  - **Apply** refuses a chip whose Subject doesn't exist, says which chip and why, and changes nothing.
- A single View pane in a narrow viewport wraps its buttons instead of squeezing its source button away.
- A gallery **Trash** that finishes late no longer moves an Inspect you opened after it.

## [0.9.1] - 2026-11-22

### Added
- Copy, cut and paste keep Context chips when you paste into another prompt field of the same scene: in Prompt Management, Writing or the timeline prompt bar. A chip that can't go where you paste it is left out with a notice, and the text still pastes; anywhere else the paste is plain text.

### Changed
- When ComfyUI refuses a run, **Generate** in the Sonder App and an Output View's **Didn't run:** (in the Sonder App, fullscreen and Mount in Tab) name what it refused, such as a sampler this ComfyUI doesn't have, instead of only "ComfyUI didn't accept the run". Further problems show on hover.
- The Launcher lists Controls that are off until their nodes are installed in one line, instead of one note each.
- Chips a text selection covers are outlined, so you can see they are part of it.

### Fixed
- Selecting text that contains Context chips, then pressing on a chip, could delete more than you selected with **Delete**, **Backspace** or **Cut**, and in Firefox **Ctrl+Z** didn't bring it back. Only what you select is removed now, and **Ctrl+Z** restores it.
- Prompt saves no longer revert or block each other:
  - A field saved in Prompt Management is no longer undone by a save from the timeline prompt bar for the same section. If both changed the same field, the later save is refused and kept as a draft.
  - Text typed into a prompt field is no longer lost when its save is refused while Prompt Management redraws.
  - A section no longer gets stuck refusing every save ("This prompt field changed elsewhere") after **Retry** or **Use server's version**, and a save sends only the fields you changed.
  - **Retry** after a refused save no longer overwrites what someone else saved; choose **Use server's version** or **Discard**.
- **Use server's version** also takes the server's version of the chips in that field's text, so the next save no longer fails on a chip you had just added there, and a chip you had deleted there comes back with the text. The save-failed bar says which of your other changes it keeps.
- **Discard** on a failed prompt draft asks in Prompt Management itself, so it works where browser dialogs are suppressed.
- **Ctrl+Z** in a prompt field undoes only that field's chip changes: it no longer brings back a chip you deleted in another field, or removes one you added there. It also keeps working after Prompt Management refreshes.
- A chip placed in two fields of a section stays when you delete it from one of them.
- A prompt edit that would leave a Prompt link or Vocal event with no place in the text is refused and kept as a draft, instead of saving a chip that stops the section from running.
- A chip added through **+ Attach** shows in the open Prompt Management right away.
- **Convert to copy** on a section Prompt link works again, and changes only the fields it fills in.
- **Customize** on a Reference chip's Summary task types unlocks the checkboxes even when no task type is chosen automatically.
- Typing while saves are slow no longer shows `Error project_version_conflict` in the diagnostics; the preview dims until it refreshes.
- Splitting a block in Writing no longer copies its Prompt links and Vocal events into the new block.
- ComfyUI's own validation dialog can be dismissed without leaving fullscreen.
- Launcher:
  - Workflows you haven't selected yet read **Select to check** instead of a count of notes.
  - A line naming missing node packs says which node each "is needed by" choice belongs to.
  - It no longer says "No seed exposed" when the seed's node pack is only missing.
  - Badges read "1 note" and "1 model missing".
- **Settings ▸ Sonder App** no longer says a package "stays loaded until ComfyUI restarts" once it is installed again.

## [0.9.0] - 2026-11-19

### Added
- Model templates have an **Audio grid**: the sample rate and block size of the model's audio encoder. **LTX 2.3 / 2.5** and **MiniMax H3** have it built in; set it for other models in **Settings ▸ Model Templates** ([Model templates](docs/generating.md#model-templates)).
- **Sonder Template Helper** node: wire a model's audio VAE into it and run the workflow to see the **Audio grid** to enter for a model without a built-in one (for example ACE-Step 1.5: 48000 Hz, block 1920).

### Changed
- With an **Audio grid**, the **Sonder Editor**'s `audio` output is at the template's audio rate (LTX 44.1 kHz, MiniMax H3 32 kHz) and can run up to one block past the window. Saved takes keep the video's length.
- The **Sonder Masks Bridge** places audio mask edges by time, so an edge can move by one audio latent.
- With a fixed seed and nothing changed, a take can now reuse sampling too and save a take with the same pixels almost at once; a sampler fed by a **Sonder Masks Bridge** mask still runs every take. To get a new result each take, set the seed to change after each run.
- The **Sonder Editor** skips its render and audio mix when the part of the timeline a run uses hasn't changed. A new take that isn't muted changes the timeline; tick **New Takes Start Muted** to avoid that ([Troubleshooting](docs/troubleshooting.md#the-sonder-editor-renders-again-with-nothing-changed)).
- A Sonder bridge no longer runs or lights up on the canvas when its connected outputs are only text, numbers or on/off values, or, for a **Sonder Driver Bridge**, **Sonder Reference Image Bridge** or **Sonder Reference Audio Bridge**, when its media and settings haven't changed. The take still records the bridge's details.
- A workflow whose only save node is not a Sonder node now does nothing when you run it again with nothing changed, like any ComfyUI workflow.
- The Editor's `fps` output is always a decimal number, so 24 fps shows as `24.0` in previews and saved metadata.
- A run stops with "… changed while this run was reading it. Run again." when a media file it is reading is replaced, and its queued job goes back to pending.
- Several **Sonder Save Bridge** nodes in one workflow register their outputs together, so the next queued run starts sooner.
- With ComfyUI's default cache, the **Sonder Editor** frees the previous take's frames and the results made from them before it renders a changed timeline, so memory peaks lower ([Troubleshooting](docs/troubleshooting.md#memory-runs-higher-while-the-sonder-editor-renders)).

### Fixed
- Takes on LTX 2.3 / 2.5 and MiniMax H3 no longer lose up to 46 ms (LTX) or 12.5 ms (H3) from the start of their audio, which made kept and frozen audio play early against the timeline. LTX audio still plays about 22 ms early, a separate issue.
- Nodes after the **Sonder Editor** and its bridges no longer run again on every take: ComfyUI reuses them while the values, frames, audio or media they take haven't changed. In the supplied workflows, a second take with the same prompt skips text encoding, an unchanged timeline skips encoding the frames and audio, and unchanged References or Driver aren't prepared again. There is nothing to set up; `--cache-none` turns it off, and [Troubleshooting](docs/troubleshooting.md#nodes-after-the-sonder-editor-run-again-on-every-take) lists what still makes them run.

## [0.8.4] - 2026-11-10

### Added
- Right-click a staged Reference item and choose **Set Reference to Selection** to give it the current In–Out range.
- Timeline items whose asset is a favorite show a ★. Turn it off under **Settings ▸ Appearance ▸ Favorite Stars on Timeline Items**.

### Changed
- Reference names say which member they mean, as Reference · Member (for example **Prop · Sonder**), on Reference lane bars, in the Attach source list and on Reference Bridge outputs. A saved workflow shows the new Bridge labels the next time its Bridge refreshes.
- **Save Video** and **Preview Video** use much less memory: they convert frames for ffmpeg one at a time instead of copying the whole batch first, so encoding starts right away. A Custom PNG Sequence save also peaks lower. The saved frames are unchanged.
- Deleting a Library member, a Reference or a staged Reference item no longer stops generation. A chip that names it leaves that part out of the prompt and is marked **Source removed** in Prompt Management; a typed `@picture(…)`-style reference to it leaves out its line. Whether the run works without that Reference is up to your graph.

### Fixed
- Reference Lane Setup focuses the first unsupported role when it opens, and keeps keyboard focus when you switch the Template.
- When a Subject chip and a Picture chip send the same member's text, the Picture chip now warns about it; untick **Definition** under **Prompt parts and routing** to send it once.
- Clicking a timeline item too narrow to show its middle selects it, and Ctrl- or Shift-click adds it. Grabbing an edge and letting go without moving no longer adds an Undo step.
- Dropping a clip on another clip of a different length swaps them without leaving them overlapping. A linked or locked clip is no longer swapped.
- Dragging a guide at the scene end starts from where it is shown, instead of jumping to the start of the scene.
- Duplicating a scene keeps its linked clips and audio linked in the copy.
- A refused scene FPS change now says why: render jobs still queued for the scene, or the 99,999-frame limit.
- In the editor, Assets and Reference Library rows say where a drag lands on the timeline. Assets rows used to point at the graph.
- A failed Assets **Refresh** says so and offers **Retry**, and keeps the list, instead of reporting **Assets refreshed**. With edits still saving, Refresh runs once they have saved.
- On Windows, a curly quote or certain other characters (such as Á, or Cyrillic) in a file's embedded metadata no longer make Sonder read it as empty: **Open Source Workflow** loads such a take's workflow. For takes saved before this, see [Troubleshooting](docs/troubleshooting.md#a-takes-workflow-reads-not-embedded-and-open-source-workflow-is-greyed-out).
- Dropping an asset on a sidebar text field, such as the Assets search box, no longer adds a loader node to the hidden graph behind the editor.

## [0.8.3] - 2026-11-05

### Added
- A new docs page, [Install Models and Node Packs](docs/sonder-app-setup.md), lists the node packs and every model file the three supplied workflows need, with folders, sizes and Hugging Face agreements. The Sonder App's **How to install** links and the Launcher's **How to install missing models** open it.
- In the Sonder App, a Mode choice that needs a missing node or model file is greyed out; hover over it to see what. When the current Modes can't run, a line under **Modes** says how much is missing, and **Show** lists it.
- When the Sonder App refuses **Generate** over a missing model file or node, it names the Mode choice that needs it (for example "Needed by Task → Edit With Words"). The Launcher shows the same names for the selected workflow.
- Seed Controls have up and down arrows (and ↑/↓ in the field) that step exactly, even past 2^53. In fullscreen and Mount in Tab they stop at the largest number a canvas widget holds.
- A resized multiline text box in Controls keeps its height in this browser, across renders and when you leave and reopen the editor.
- The Views pane picker and pane titles show a Driver lane's own name, as the timeline header does.
- While only In or Out is set, the generation readout's tooltip says **Generate** still uses the full scene until you choose the other point.
- A Mode choice can also apply a choice from another category: in Manage, open the choice and pick it under **Also applies**. One click (and one Undo on the canvas) sets both; changing the included category by hand makes the first read **Custom**. An older Sonder version ignores the link and drops it when that choice is updated.
- The Views pane picker and Manage's Views list name the subgraph a node sits in (for example **Sampling › SamplerCustomAdvanced**) instead of only "Inside a subgraph". Workflows exported before this version, and Sonder App workflows without a Relay, keep the old text.
- A take keeps the full text of a long text Control, such as a song's lyrics or style, up to 24 KB per take. In the Asset Gallery its **Controls at run** cell says how many characters it holds, and **Copy value** copies all of it exactly. Search still reads the first 512 characters, and takes made before this version keep only their preview.
- A take records the Mode choice each category was on when the run was queued, under **Modes at run** in the Asset Gallery. A category whose settings you changed by hand reads **Custom**. Search finds takes by Mode, for example `field:task=edit`.

### Changed
- The Launcher marks a workflow **Missing nodes** only when its current Modes need them. It no longer warns about a pack that only other Modes use, or passes over such a workflow when preselecting one. A workflow whose current run has another problem, such as a switched-off Save, reads **Can’t generate**.
- **LTX 2.5 Edit & VFX** is one starter now (formerly **LTX 2.5 Edit & VFX — Prompt Relay**). It starts on **Prompt Method → Standard**, which needs no Prompt Relay; **Timed Prompts** is greyed out until the pack is installed.
- Sonder App runs no longer need the model files or node packs of Modes that are switched off: a Task needs only its own LoRA and model files, and **MiniMax H3 References & Swaps** needs the SAM3 checkpoint only with **Mask On**. On the canvas, every loader that isn't muted still needs its file.
- A workflow with node packs this ComfyUI lacks now opens in the Sonder App; **Generate** refuses only when the chosen Modes use them.
- The bundled starters' **Models and downloads** notes list each Task's files again, and their switched-off **Additional LoRAs** row reads **None**.
- Labels, notes, layout and the description you customized on a bundled starter reset once with this update; values, Modes and app-only Controls are kept.
- The supplied workflows' setup notes say to click **Extensions** at the top right of ComfyUI, install the node packs in **Nodes Manager**, then click **Apply Changes**. LTX 2.5 Refine & Upscale's note searches **LTXVideo**, which finds ComfyUI-LTXVideo. The Edit & VFX notes link the install steps for ComfyUI-PromptRelay, which isn't in Nodes Manager, and no longer say to restart ComfyUI after adding model files.
- Reference lanes that share a recipe can be selected together whatever their prompt overrides. The Prompt Bridge's **reference_prompt** combines them in lane order, each override in place of its lane's part, with the recipe's **Prompt prefix** and **Prompt suffix** once. A lone lane still uses its override as the whole prompt. The same override on several lanes now appears once per lane.
- A refusal that changed nothing (a Reference drop that can't be staged, a split with no effect) closes on its own: it follows your warning duration setting, or 6 seconds when that is set to stay until dismissed.
- On a narrow window the editor toolbar stacks its groups on rows instead of overlapping them.
- In Controls, a seed's label sits above its field, arrows and mode, so the number stays readable in a narrow sidebar. In the Cards layout the seed field fills its card and the mode sits under it, so the number stays readable at every panel width.

### Fixed
- A run whose prompt holds an invalid character (a lone UTF-16 surrogate, which ComfyUI accepts) saves its take instead of failing at the save with metadata embedding on.
- Reloading a Mount in Tab page keeps the editor open, on the same scene and selection, and a run in progress keeps reporting. It used to say the project was open in another editor host.
- A duplicated Mount in Tab or Sonder App tab takes over, and the original stops editing and offers **Take over**. Before, a tab that lost its session could still change the project from the keyboard.
- A mounted edit made while the canvas page is away says the canvas isn't connected and that nothing changed, and the Controls tab says so too, instead of "This tab no longer owns the editor" and "Loading controls…".
- The Render Queue in a mounted tab and the Sonder App follows retried jobs through to Completed instead of sometimes stopping on Running or Pending.
- Editor session ids are no longer shared with other pages on the same ComfyUI, and session diagnostics answer only on the ComfyUI machine.
- A switched-off LoRA row whose file isn't installed can be edited from Controls in fullscreen, Mount in Tab and the Sonder App.
- Integer Controls step by the node's declared step (tile size by 32, not 1).
- A View pane's **Run** in Mount in Tab works when the browser reaches ComfyUI over plain HTTP from another computer.
- The editor's **?** shortcut overlay lists **A** (animatic mode).
- When LTX 2.5 Refine & Upscale's LTXVideo nodes are missing, ComfyUI's missing-node help points to the public ComfyUI-LTXVideo repository instead of one that doesn't exist.
- In **Controls at run**, **Copy** is greyed out on a long list setting the take had to shorten, instead of copying the shortened list as if it were complete.
- A Control note's **More** works on the first click after you leave a field.
- Switching workflows in the Sonder App while a Mode choice is loading is refused with a message, instead of switching on its own once the load ends.
- Clicking the pane-count or arrangement buttons no longer leaves the keyboard focus ring on them.
- Another editor tab on the same workflow follows a return to one Views pane.
- Clicking the viewport's progress bar while playing keeps playing from there instead of jumping back; ←/→/Home while playing do the same, and End stops at the end.
- **Render Queue** shows its real count as soon as the editor opens, also while collapsed, instead of **(0)** until the first take (Mount in Tab and the Sonder App).
- The Launcher names the folder for the LTX sampling preview file (**vae_approx/**) on an install that has none yet.
- The Launcher's **ComfyUI** status and workflow rows read **Generate unavailable** while the Sonder App packages are missing or unsupported (also after a failed Generate), instead of **Connection problem** and **Ready**.
- While ComfyUI is still starting, the Launcher shows **Checking…** and loading lines instead of **Unreachable** and an empty project list. If ComfyUI stays slow it says so, and a project or workflow list that can't load says so with a **Check again** button.

### Removed
- The separate **LTX 2.5 Edit & VFX** starter without Prompt Relay. Values, Mode edits and app-only Controls you set in it don't carry over: the remaining starter keeps those of the former **— Prompt Relay** version.

## [0.8.2] - 2026-11-02

### Added
- **Sonder LTX 2.5 Edit & VFX**, **Sonder LTX 2.5 Refine & Upscale** and **Sonder MiniMax H3 References & Swaps** now show a thumbnail in ComfyUI's **Templates**.

### Changed
- **MiniMax H3 References & Swaps** (example and Sonder App starter) uses visible timeline footage for swaps, adds independent Mask On/Off Modes through the Masks Bridge, and shares one Swap Strength control. Existing starter users should choose Task and Mask again after updating.
- New clips across the README and docs show the editor at work, including the README's See it work section.

### Fixed
- The LTX 2.5 and **MiniMax H3 References & Swaps** workflows no longer reject a run over a LoRA their notes never listed: the switched-off **Additional LoRAs** row now names a file the workflow already needs.
- **MiniMax H3 References & Swaps** notes now also say how to open a project and generate in the Sonder App.
- The **LTX 2.5 Edit & VFX** example now opens on **Make a New Video** and **Standard** with its unused nodes muted, instead of showing **Custom** with nothing selected.
- The **Models and downloads** notes of **MiniMax H3 References & Swaps** and **LTX 2.5 Edit & VFX** now say to download every listed file: ComfyUI checks all of them before a run, whichever Task you choose.

## [0.8.1] - 2026-10-31

### Added
- Masks Bridge accepts a moving spatial mask for LTX and MiniMax H3 video. Edits stay inside the generation window and respect existing video pins.

### Changed
- **LTX 2.5 Refine & Upscale** (example and Sonder App starter) masks through the Masks Bridge with **Grow Mask With Blur**, replacing the removed `LTXVPreprocessMasks`. Its Mask Settings match MiniMax H3's, and it now starts on **Refining Pass Only** with **Mask Off**. If you used the 0.8.0 starter in the Sonder App, choose **Passes** and **Refine Pass Spatial Mask** again: a few earlier choices don't carry over.

### Fixed
- In the Sonder App, a node a workflow update adds to a switched group now follows the group's saved setting instead of running on its own.

## [0.8.0] - 2026-10-30

The Sonder App release: run a workflow from a page of its own, change its
settings from the editor with Controls and Modes, and watch its outputs beside
the scene in up to four viewport panes.

Unless an entry says otherwise, new editor features work the same in
fullscreen, a mounted tab and the Sonder App.

### Added

#### Sonder App (experimental, optional)
- Run your workflows from a page of their own, without the ComfyUI canvas. Install it from the editor's **Settings ▸ Sonder App (experimental)**. It runs through the Comfy SDK (`comfy-sdk`) and a local API proxy (`comfy-api-proxy`) against your running ComfyUI, and every take lands in your project as it would from the canvas.
- **Launcher:** lists your projects and imported workflows (any ComfyUI **Export (API)** file with a Sonder Editor) and opens the editor on the pair you choose. A workflow that needs node packs this ComfyUI lacks is marked **Missing nodes** with the packs that provide them, and missing model rows show the full path where each file goes.
- **Generate** (1–8 takes per click) beside **+ Queue**.
- Starter workflows, the new example workflows below exported for the API: **LTX 2.5 Edit & VFX**, **LTX 2.5 Refine & Upscale** and **MiniMax H3 — References & Swaps**. Edit & VFX needs no Prompt Relay; **LTX 2.5 Edit & VFX — Prompt Relay** is the same workflow with timed prompts.
- A **Workflow** menu at the top of the Controls panel switches to another imported workflow without leaving the project, scene or timeline.
- **Export as API** shares Sonder App values and curated Controls with another Sonder App.

#### Controls
- **Sonder Control Relay** node: a workflow's Controls menu. It shows the node settings you choose in the editor's **Controls** tab, with labels, groups and Markdown notes, and the Sonder App reads the same menu from an **Export (API)** workflow.
- **Controls** tab: edit workflow values, seed modes and notes beside the shared take settings, as compact **Rows** or **Cards**, with search, a personal scale and **Advanced** settings. Hover a setting's name, or Tab to its value, to read the node's own help for it.
- **Manage:** expose, restore, rebind, rename and annotate settings; add them with **+ Setting** beside **+ Note** and **+ Group**; drag settings and notes within and between groups; create, rename, reorder and ungroup groups and mark one Advanced; give the workflow a description, also shown in the Launcher. Cleanup removes Controls whose settings are gone, and **Restore all** brings back settings exposed before.
- **Modes:** group whole setups into categories of exclusive choices, shown as a table above the Individual Controls. Click a choice to set its Controls and node switches together. Author them in Manage; Modes travel in the saved workflow and in Export (API).
- **Node switches (Enabled / Bypassed / Muted):** switch a node, a subgraph or a canvas group from Controls, and save switches in Modes choices, so one choice can, say, skip a first pass.
- Reference Selector lanes, the Driver Selector's lane and the Save Bridge's target folder can be Controls.
- ComfyUI's LoRA stack loaders (**Load LoRA (Model)** and **Load LoRA (Text Encoder)**) are one Control holding the whole list: add, remove and edit rows, and save the list in Modes choices.
- Notes: **Show notes** (Settings ▸ Controls, on by default) hides the workflow's notes so you see only the settings. A note whose first line is bold or a heading collapses from that line.

#### Viewport and Output Views
- **Viewport panes:** show one to four sources at once, in a row, a column or a grid: the composite, Guides, a Driver lane or an output View.
- **Output Views:** pick an output node from a pane to show it there. Run that output alone, cancel it, or hold a result to compare with the next; rename, reorder and delete Views in Manage.
- A View can follow the timeline: a Save Video take, or an output with timing you set in Manage, plays and scrubs with the editor and can take over the sound.
- **Sampling previews:** watch a sampler's newest preview in a pane, labelled with its step, while the workflow runs. KJNodes **Model Preview Override** works too.

#### Runs and takes
- One notification per run, the same on the canvas and in every editor host: what the run is doing (Queued, Rendering frames 40/144, Encoding frames, Saving the take) with its elapsed time, then a receipt with the range it rendered, which queued job ran and the Modes in effect.
- **Restore Take Placement** (Settings ▸ Timeline Behavior, on by default): drag a take from Assets and it comes back with its original trim, at its original time in its own scene or where you drop it in another. Drop it on the ruler to bring its sound back too.
- **Keep take padding** (Settings ▸ Render, off by default): place a new take with the extra frames a model renders to meet its frame rule.
- **Controls at run:** a take, video, PNG sequence or Save Bridge file made from a workflow with Controls records the values its run used, in the asset details, and `tracked:` and `field:` search finds them. Native LoRA stacks show their rows with strengths and an On/Off/Skipped status, without a Metadata Collector.

#### Proxies
- Video your browser can't play, such as ProRes and Lossless FFV1, now plays everywhere you preview it, through a playable copy Sonder builds. **Settings ▸ Proxies** sets the preset and when proxies build, and the gallery can build, rebuild or remove a video's proxy.

#### Prompts and References
- Attach offers **New Subject…** in its Reference list, to create a Subject from the chosen picture as you attach it.
- A Subject mentioned with `@handle` that no definition reaches gets a warning.
- An empty prompt field shows what it is for, in the timeline editor and in Prompt Management.
- Prompt Management › Reference Prompting: each staged item's derived prompt has **Copy**, **Edit as override** and **Clear**.
- Reference Lane Setup opens by itself after you drop the first item onto a new or empty Reference lane. Turn it off in Settings › References › **Open Lane Setup on First Item**.

#### Timeline
- Snapping: a moved item's end snaps as well as its start, and Reference item edges are snap targets. Settings ▸ Timeline Behavior adds **Snap Playhead on the Ruler** and **Snap Razor Cuts**, both off by default.

#### Projects and example workflows
- Example workflow **Sonder LTX 2.5 Edit & VFX**: editing and effects chosen from Modes: edit with a prompt or an edited picture, remove people, make subject masks, follow a video's layout, body movement or outlines, add sound, or make new video and sound.
- Example workflow **Sonder LTX 2.5 Refine & Upscale**: refine existing footage, upscale it to twice the timeline's width and height, or both, with optional character or background masking.
- Example workflow **Sonder MiniMax H3 References & Swaps**: swap a person in existing footage for someone new, keeping the performance and sound, or generate from picture, video and sound References.
- Projects carry a stamp of the Sonder Editor version that saved them, so a later version can name the update a newer project needs.

### Changed
- New projects are created in the current storage format. Sonder versions before 0.6.0 can't open them.
- MiniMax H3 Full Reference: a Reference chip attached to a prompt section, rather than placed in its text, no longer puts its `<Subject N>` mention in front of the description. Turn **Scene mention** on in the chip to keep the old behaviour. Existing projects compile this way from now on.
- Linking a project folder and turning on external project links work only in a browser on the ComfyUI machine.
- The built-in **LTX 2.3** model template is now **LTX 2.3 / 2.5**.
- Documentation reorganized around step-by-step goals, with new pages for Controls, the Sonder App and its workflows.
- The Sonder Editor node shows ComfyUI's progress bar while it renders frames.
- A mounted editor tab is titled after its project ("Project · Sonder Editor").
- Render Queue: a job that is waiting again or has failed says why on a second line.
- Reference Lane Setup previews each item's prompt with Copy, and under MiniMax H3 lists each member's `<Picture N>` and which Subjects cite it.
- MiniMax H3 Full Reference: empty-field guidance follows MiniMax's reference guide (Subjects for characters, props, scenes and styles; standalone Pictures for frame anchors).
- Prompt: the warning about a typed label such as `[Shot 1]` or `<Picture 1>` says to insert it as a chip or an @handle instead.
- Enqueue errors about a Reference staged twice or missing its definition name the Reference instead of its id.

### Fixed
- Editor renders and timeline exports read each clip's frames in order instead of seeking for every frame: a scene with a large Lossless FFV1 upscale went from about 1.5 s to about 0.13 s per frame in our tests. The render cache starts fresh once after updating.
- Cancel stops an Editor render within about a frame.
- Drivers stay aligned with renders a model's frame rule pads: a Driver that reaches the end of the generation window holds its last frame over the added frames. A Driver a frame or two short no longer stops the run.
- Near the scene end, the generation mask no longer runs past **Mask Post** further than the model's frame rule requires.
- Take placement: a take lands on a free row, never on a clip added during generation, and covers the Selection plus Mask Pre/Post without extra frames.
- With `--cache-none` or short of memory, the Editor no longer renders twice in one run, Save Video no longer saves a second take, and Save Bridge no longer misses files its saver already wrote.
- A ProRes or FFV1 clip no longer paints the viewport black, latches Compare's play button on Pause, or leaves Crop, Trim & Preview black.
- A Save Bridge run that errors or is cancelled returns its queued job to Pending instead of marking it Failed.
- **Queue selected output nodes** no longer takes a Render Queue job for a Save that doesn't run.
- Queue: a save node whose "mark queue complete" comes from a Primitive Boolean completes the job when it is on, and a render that fails after taking a job returns it to Pending right away, even with no editor open.
- A queued job's guides render with their own fit and crop, as a live run's do.
- Notifications that switch between a warning and an error on one subject no longer stack up.
- Prompt: a Shot inserted at the cursor appears where you put it, as its own numbered shot (`[Shot 2]`, `[Shot 3]` …) counted across the render window.
- Prompt: Attach and the Mention menu no longer offer a "Subject: <Reference>" row for a Reference with no Subject yet, which made the run fail.
- MiniMax H3 Full Reference: the Preservation detail warning names the label and the field, its **Fix** opens that chip, and preserved prose from outside the render window no longer raises it.
- Guides Bridge Start and Driver Selector panels follow editor edits, scene switches and project switches instead of staying stale until Refresh; Reference Selector and Reference Bridge nodes follow a project switch too.
- Save Bridge Target Folder applies what you type on Enter or when you leave the box, and no longer writes old text back over a folder set elsewhere. The "bridge asset saved" notice waits until the bridge has finished saving.
- Sonder Selector: a choice fed by a link no longer fails ComfyUI's check before the run.
- Timeline snapping: dragging a guide no longer stops the same-numbered prompt section from being a snap target, and a drag no longer snaps to where a swap preview briefly moved a neighbour.
- Link project folder refuses a project already in the projects folder with that reason, instead of reporting a name collision.
- Mounted editor: a brief websocket interruption no longer drops canvas presence.
- Assets: Open Source Workflow is greyed out in a mounted tab and for takes saved without a workflow.

## [0.7.8] - 2026-10-14

### Fixed
- Sonder Switch: selected branches run correctly on ComfyUI 0.40+, which now honors lazy scheduling for growing inputs; dormant branches are skipped.

## [0.7.7] - 2026-10-03

### Added
- Settings → References: choose project-wide image fitting and a crop anchor for batch, temporal and separate-slot recipes. Defaults to Fill (crop), Center; sheet layouts stay recipe-defined.

### Changed
- References: batch, temporal and separate-slot recipes now crop each reference to fill its output instead of padding it with edge pixels, in existing projects too. To keep the previous look, choose Settings → References → Fit (edge pad). Jobs already queued keep edge padding.
- Reference Lane Setup: each recipe setting you change is saved, and undone, on its own. Changes made while an earlier one was saving used to share one Undo step.

### Fixed
- Reference Lane Setup: clearing a member's saved role or retention now saves. It used to say it could not be saved yet.
- Reference Lane Setup: a strength or mute edit is no longer refused because of another member on the item, such as one that no longer suits the lane's recipe.
- Reference Lane Setup: when a recipe change fails, a change queued behind it no longer saves the failed value. Locking or renaming the lane no longer saves the recipe again.
- Reference Lane Setup: deleting a custom recipe now switches its lane to Detached even when the delete's answer was lost, once it is found to have saved.
- Reference Library: two refused deletes no longer put staged items back on the timeline in a different order.
- Timeline: a Reference item whose saved members carry a field this version doesn't recognize can be deleted again.
- Timeline: moving a Reference item to a typed Start, or splitting it, while a member role or retention change is saving now waits for that change, so both halves of a split keep it. Dragging or trimming the item says it is still saving instead.
- Item editor: on a locked lane it opens read-only and says why, instead of applying your edit and then undoing it.
- Item editor: a negative or unreadable Start now shows a message and restores the field. It used to do nothing.
- Scene duration: making a scene shorter no longer moves or squashes its Reference items, on locked lanes or unlocked ones. Items past the new end stay where you placed them and come back when the scene grows. Trimming the right edge of one that starts past the end, or dragging one in alongside other items, now says why it can't, instead of cutting the item short.
- Scene duration: a duration above 99,999 frames is refused with a message. It used to be saved, and a mistyped value could leave a scene millions of frames long.
- Guides: on a locked guide track, the Guides popup's fields and Replace guide now refuse before changing anything. They used to show the change, then undo it.
- Prompt Context: a setting you cleared came back after saving. Re-enabling a Reference chip's Summary through Attach, and repairing an identity's old voice binding, are the ones you would notice. Both now save, and a re-enabled Summary goes back to following its default.

## [0.7.6] - 2026-10-01

### Fixed
- Timeline: right-clicking an item on a locked lane opened no menu. It now opens that item's menu and leaves the selection alone. Inspect in Gallery, Set Selection, Add Frame to Guides and the other entries that don't change the item still work, and the rest show "(locked)".
- Timeline: on a locked lane, Delete Items in Lane and Remove Lane showed the change, then restored it when the save was refused. On a locked lane's header they are now greyed out with "(locked)", as are Delete Lane and Move Items and Delete Selected Lanes. When only the lane the items would move to is locked, Delete Lane and Move Items names that lane.
- Timeline: Delete Items in Lane failed with an error after its confirm on a Reference lane. It now deletes the lane's items.
- Timeline: on a locked prompt track, Edit Prompt did nothing, and Mute Section selected the section before refusing. Both are now greyed out. Mute Section is also greyed out when a linked item is locked.
- Timeline: with a linked prompt section in a multi-selection, the prompt row no longer offers the same Delete twice.

## [0.7.5] - 2026-10-01

### Changed
- Reference Lane Setup: adding or deleting a staged item and editing its range, strength, sequence length, mute, prompt override or members now show at once and save in the background, instead of waiting about a second for the server. A member role or retention change still waits for the server, and other edits of that item wait with it.
- Reference Lane Setup: Edit as custom, Save as custom, and Update, Rename or Delete of a custom recipe show at once and save in the background.
- Reference Library: editing or deleting a Reference or a member now shows at once and saves in the background, and the form closes when you save. Removing a member or deleting a Reference takes its staged bars off the timeline at once too.
- Reference Library: a new Reference or member can be used while it is still saving. You can edit it, remove it, reorder it, drag it onto the timeline or add it there, and each change is saved after it. Context chip pickers list it once it has saved.
- Reference Prompting: changing a member's handle or its defaults shows at once and saves in the background. Save defaults saves only the fields you changed, and a handle another Reference or identity already uses is refused before anything is sent.

### Fixed
- Reference Lane Setup: a second edit made while the first was still saving was silently dropped. It is now saved after the first.
- Reference Lane Setup: a refused item edit also removed the Undo step of an earlier edit of the same kind.
- Reference Lane Setup: an invalid role or unsupported recipe value no longer takes keyboard focus again after every edit.
- Reference Lane Setup: clearing a member's saved role or retention appeared to work, then reverted later. It now says it can't be saved yet.
- Reference Lane Setup: choosing a custom recipe that was deleted elsewhere now says so and keeps the lane's recipe, instead of pointing the lane at a recipe that no longer exists.
- Reference Library: a second edit of a Reference or member made while the first was still saving, or removing a member just after editing it, was refused as "changed elsewhere". Both are now saved in order.
- Reference Library: saving an edit no longer reverts a field another tab changed while the form was open, when you did not change that field yourself.
- Reference Library: when the answer to creating a Reference was lost, a Reference with the same name created elsewhere could be taken for it, and the warning that yours was not saved never appeared.
- Reference Prompting: attaching a member right after changing its handle was refused as "changed elsewhere". It now waits for the handle change and uses the new handle.
- Removing a Library member or Reference, or permanently deleting the asset of a staged Library member, now updates the timeline in every scene. Its staged bars used to stay until the editor reloaded, and editing them failed.
- Dropping a Library member onto a staged Reference bar while another edit of that item was saving could be refused, and a failed drop refetched the scene over edits queued behind it.
- A failed Reference staging drop on the timeline shows one message instead of two.
- Deleting a prompt format that is still in use shows one message instead of two.
- Asset gallery: right-click menus in the fullscreen Inspect metadata panel (Copy, Pin to top, Filter by this field, Pin section) now appear. They opened behind the overlay, unseen, and held Escape and the arrow keys until the next click.

## [0.7.4] - 2026-09-29

### Changed
- In the full editor, a timeline edit that can't change the prompt preview or the Reference nodes no longer refreshes them. That covers moving, trimming, cutting or muting a clip, and locking, coloring or renaming a media lane. On a large project each such edit used to keep ComfyUI busy for another 7–8 seconds after its save.
- Prompt Management's preview for the current selection and its view of sections outside the selection now arrive from a single request, and the current selection shows first. Changing only the selection refreshes just the current-selection preview.
- MiniMax H3 prompt previews and the Reference nodes no longer read every asset's generation details. On a 757-asset project the preview now arrives in about 1 second instead of 2–8.

### Fixed
- A timeline edit could silently undo a change saved to the project a moment earlier when the editor had not yet learned the project's current version. It is now always checked against that version.

## [0.7.3] - 2026-09-28

### Fixed
- Smoother playback, most visibly on continuous shots: motion inside a clip no longer stutters, and cuts no longer skip the outgoing clip's last frame, step back, flash a frame from outside the edit or briefly pause the picture and sound.

## [0.7.2] - 2026-09-27

### Added
- Compare mode can favorite: each side has a star on the stage, `S` favorites the side the arrow keys cycle, and the pickers mark favorites.
- In the Favorites view, Compare becomes an elimination round: unfavoriting a take brings in the next one from that side's list, down to the last favorite. Single Inspect moves on to the next favorite instead of closing.
- Unfavoriting an asset in the Favorites view, in the gallery list or in Inspect, shows a "Removed from Favorites" notice with Undo. Undo makes it a favorite again and puts it back where it was, as long as the take that replaced it is still on screen.

### Changed
- In the full editor, a timeline edit that doesn't change which assets the scene uses (moving, trimming, cutting or muting a clip, locking or renaming a lane, and their Undo/Redo) pauses the editor for much less time, and no longer stops a video playing in the asset gallery's inspector.

### Fixed
- Picking or cycling an asset in Compare no longer blinks either side: each side keeps showing its image or video frame until the new one is ready, and an image no longer jumps slightly in size while it loads.

## [0.7.1] - 2026-09-26

### Changed
- The Guides popup responds at once: a strength change, Hide/Show or frame change shows on the timeline and in the popup immediately and saves in the background, instead of waiting for the save and a full scene reload. A change that cannot be saved returns to the saved value with a message, and a strength or Hide right after moving the same guide's frame is no longer refused as stale.
- The asset gallery responds at once: favorite (S), rename, move to folder, Move to Trash and Restore, single or bulk, show immediately instead of after a save and a full asset-list reload. Trash still asks first when an asset is in use or a favorite. A change that cannot be saved returns to the saved value; one whose answer never arrives says it could not be confirmed and reloads the list.
- The Reference Library responds at once: a new Reference, a new member and Up/Down show immediately, marked "Saving…" until saved, and the create form closes on Save. A change that is refused disappears again and hands its form back, unless another Library form is open by then; one whose answer never arrives stays marked "Not confirmed" until the Library can be read again. Pressing Up or Down several times in a row now applies every press instead of refusing the second, and the Library no longer blanks to "Loading references…" while it refreshes.
- Undo of the edit you just made, and Undo/Redo back and forth, show on the timeline at once instead of after a round trip to the server (about half a second). The first Undo of a session, older steps in a row of Undos, and an Undo after something else changed the project still wait for it.

### Fixed
- A Reference Library change could stay hidden after it had saved when another Library read was in flight at the same moment; it now shows once saved.
- A Reference lane recipe edit made while the previous one was still saving is no longer silently discarded. Recipe fields now update at once, and a change that cannot be saved returns to the saved value with a message, even when the server is unreachable.

## [0.7.0] - 2026-09-25

### Added
- **Sonder Gate** skips an optional input's whole upstream chain per lane: a closed lane never evaluates its value and emits nothing, so a Reference Bridge set to `nothing` now works with a resize or other node in between. Lanes grow as you connect them, and the canvas flags a lane with no condition or one feeding a required input.
- The Metadata Collector records a wired subgraph by name with the values of its inputs, instead of only the inner node that produced the output; the producing node's other values and any Power LoRA on that branch follow as their own sections.
- Asset Gallery details now offer Copy on read-only fields, prompts, names, paths, raw metadata, and Where Used information, with keyboard access and Power LoRA row JSON. Right-click copies anywhere; in Compare, where right-click filters B, a Copy button appears on hover instead.

### Fixed
- Copy on a capped tracked-metadata field now copies the complete saved value. On an older asset that cannot isolate the field, it says it is copying the whole section's raw text.
- The Asset Gallery inspector no longer blinks while an image preview loads, and its metadata panel stays in place when you select the next or previous asset instead of drifting up or down.
- Stepping through images in the full-screen Inspect view no longer flashes black between assets: the previous image stays on screen until the next one has faded in.

## [0.6.0] - 2026-09-24

**Project format change: a project saved by this version can no longer be opened by 0.5.0 or earlier.**
Projects move to storage format 3, which uses shorter full-hash filenames for durable components, and
nothing in the project is lost or altered. Format-2 projects migrate automatically on their next
version-bumping save. Format-1 projects keep their format until a history edit, then migrate on the
following save.

### Added
- The gallery preloads generation metadata. Inspecting an asset loads its details without reloading the asset list, and the next 50 assets in your direction of travel (gallery list, inspector, or the active compare side) load in the background, as do assets that arrive while a gallery is open. Three Asset Gallery settings control this: **Preload Following Assets**, **Preload New Assets** and **Max Cached Provenance Details**.

### Changed
- MiniMax H3 Summary task types are checkboxes in the identity editor, the Attach dialog and the chip editor. Each check shows where it comes from (an identity, a member, or the staged Roles), and opening or saving a dialog keeps an automatic choice automatic. **Customize** makes the checks editable; **Reset to inherited** returns to automatic. Attach and the chip editor also show the scene-wide task types from the last compile.
- `tracked:` and `field:` searches, in the gallery and both compare pickers, no longer reload the asset list and reuse metadata already loaded. A search waits until every asset is searchable, showing that it is loading, and offers Retry if loading fails.
- **⌇ Split Here** acts only on the selection and now also splits prompt sections. With nothing selected it shows a message. Splitting several selected items is one Undo step.
- Splits, typed-frame moves, moves to a new lane, consolidating onto one lane, Reference staging, link badges and predictable Undo/Redo steps now appear on the timeline before the save finishes. A failed edit restores the timeline.
- Repeated clicks on one lane header's hide control, mute toggles on one selection, and clip-role conversions share one save per save already running. Clicks on different lanes remain separate Undo steps.
- Project reads and saves, including the first automatic format migration, run on their own worker threads, so thumbnails, probes and uploads no longer wait behind them. Setting a scene option to its current value no longer saves the project.
- When a save collides with a running render, the editor retries only edits that name their target by an identity the server checks. An edit that names a lane, section or position by its place in a list is refused and the timeline restored, so it cannot land on the wrong lane.

### Removed
- The standalone `DELETE` routes for clips, guides, prompt sections and audio tracks, and the dedicated guide-swap route. Use the scene mutations endpoint, which checks the target's identity and keeps link groups intact.

### Fixed
- The Prompt, Guides and Reference Lane panels act on the wrong item after Undo. They now repaint when Undo, Redo or a save changes what they show, but not while a field in them has focus, and an action on an item that changed since the panel was drawn is refused with a message.
- Delete, Space and other timeline shortcuts reached the timeline behind an open Prompt, Guides or Reference Lane panel. Only Undo and Redo pass through now, and Escape closes the Guides panel without leaving fullscreen.
- Enter and Shift+Enter in the prompt editors insert the line break at the caret. In the Writing draft, Enter lost the break, moved the caret, or turned a prompt link into plain text. Deleting the last line's text no longer leaves a blank line.
- Undo got stuck on "Scene changed elsewhere" after locking several lanes quickly, toggling one setting during a save, renaming a lane, changing a Reference lane's recipe, or a take landing on a new lane. Lane renames and recipe changes are now Undo steps, a take's lane is kept, and Escape while renaming a lane discards the name.
- Fullscreen Undo/Redo after clicking an editor button could advance ComfyUI's graph history, including in subgraph editors.
- Guide swaps can be undone and redone, and a refused swap keeps the Redo history.
- Undo on a scene that already has items past the scene end, or overlapping on a lane, leaves those items as they are. A refused Undo names the rule, items, lanes and frames.
- A second cut made before the first finished saving did nothing; three quick cuts on one clip now give four pieces. A cut outside an item, on a locked lane, on a Driver clip or on empty space shows a message, a partly-crossing selection splits the items it can and names the rest, and splitting a prompt section refreshes the Prompt tool.
- A move, trim or delete on a just-split clip or audio track, made before the split finished saving, reached only that piece and left its linked partner behind. It now applies to the whole linked group.
- A second Library member dropped onto a Reference item that was still saving was refused and lost. It now appends to the item.
- Deleting a lane or a linked selection, adding a guide or dragging one onto an occupied frame, Writing-mode Apply, Reference staging, and linking a row an Undo moved are refused with a message when the target changed first elsewhere (a render writing the project, or another editor). Replacing a guide you can see works as before.
- Deleting or duplicating a scene, or deleting a saved selection, while a render writes to the project could discard the render's change. If the connection drops before the answer, the editor now reports that the outcome is unconfirmed.
- Emptying the trash or permanently deleting assets removed the media before the change was saved. If the save fails now, the files are put back and the assets stay in the trash.
- A finished timeline export could be deleted when its registration failed or it was cancelled late. The file is kept, and the message names it and explains how to add it back from the gallery.
- A failure to read the project's stored data was reported as a bad request containing the server's folder path, which could also be written into the project file. It is now a server error with a plain message. One case still shows the path: an export that fails after its file was saved.
- Saving a prompt identity stored an empty Summary task-type list when none was chosen, so its attachments ignored task types set on its physical References. An identity saved that way keeps the list until you press **Reset to inherited**.
- One asset whose metadata failed to load stopped the others loaded with it. Each now loads independently and offers Retry on failure.
- Sonder Cluster lost its saved lane and branch counts, and moved connections off their named sockets, when loading or switching workflows in newer ComfyUI frontends.

## [0.5.0] - 2026-09-14

Audio processing now has a minimum FFmpeg version. If exports or previews
start refusing audio after this upgrade, see **Troubleshooting** in the
README — a system `ffmpeg` on your `PATH` takes precedence over the binary
this pack bundles, and an older one must be updated or removed.

### Added
- Project-wide Keep/Drop for out-of-window Reference text, with independent per-chip overrides and visible markers.

### Changed
- Audio processing now requires FFmpeg 7.0 or newer. An older binary is refused by name rather than mixing incorrectly, and a system `ffmpeg` on `PATH` takes precedence over the bundled one, so an older system install must be updated or removed.
- The pack now requires `imageio-ffmpeg` 0.6.0 or newer, whose bundled ffmpeg meets the audio floor above; a fresh install no longer leaves an older bundled binary in place. `Pillow` is pinned to 9.1 or newer for the resampling API the thumbnailer already used, and `imageio`, which the pack never imported, is no longer installed.
- Playback auto-scroll advances by pages, keeping more upcoming timeline content visible.
- Video presets now set a keyframe interval so clips scrub and play smoothly: Editing Master MP4 is all-intra (every frame a keyframe; it scrubs instantly but files are roughly 2.3x larger), and Compatible/High Quality MP4 place a keyframe every 2 seconds.
- Fullscreen playback keeps a soft memory target for the video it holds in RAM, freeing idle media oldest-first. Media in use by the playhead or prebuffer is never dropped, so the figure can exceed the target on heavy scenes.
- Editing Master MP4 and audio-only exports now use 24-bit FLAC; ProRes uses 24-bit PCM and FFV1 uses 24-bit FLAC.
- The Editing Master MP4 preset description now names it the recommended round-trip master and warns that browser and OS preview are not guaranteed.
- Silent Editor output uses 48 kHz; Reference placeholders follow the highest live native rate, or 48 kHz when empty. Audio socket shapes and ordering remain unchanged.
- Stored audio volumes above 100% now render at 100%, matching timeline playback; stored project values remain intact.
- Non-winning Reference chips warn instead of refusing generation; deleted bindings still block. Legacy project-less replay now composes prompts for non-winning Reference chips.
- Boundary Prompt and Reference thresholds measure overlap relative to the shorter item/window span; short windows can retain neighbors previously dropped, including at the default prompt threshold of 10%.
- Frozen threshold values use the current coverage rule when resolved again, including legacy v0.2.2 prompt replay.
- The README and guides are corrected and expanded: the editor node's outputs, its three surfaces, project creation and a minimal text-to-video graph are documented, MiniMax H3 is listed among the built-in model templates, and out-of-window Reference chip text, lane reorder and the References section of Generating are covered for the first time. "Render window" is now "generation window" throughout, matching the toolbar.

### Fixed
- Reduce small-viewport playback draw cost with a bounded source-sized video scratch canvas.
- Reuse unchanged timeline layers during playback to reduce per-frame repaint work.
- Incoming pre-rolled clips target their source-frame timestamp so startup jitter does not advance the picture by one frame at a cut.
- Cancelled playback prefetches release their acquisition protection, allowing the memory target to reclaim them while preserving other consumers and immediate teardown cancellation.
- The Save Video preset description no longer paints over the widgets below it; the help box now reserves the height its text actually needs.
- Fullscreen playback pre-rolls eligible incoming clips to reduce boundary freezes; clips without source lead-in keep normal preparation.
- Passed playback clips release their media holders so the memory target can reclaim idle sources; scrubbing back under pressure may re-fetch them.
- Paused previews avoid fetching fully covered video layers and fall back when the covering media cannot resolve or cover the canvas.
- Playback memory presets retain their selected values, default to the named 1 GB preset, and hide the custom-unit suffix beside named presets.
- ProRes and Lossless FFV1 assets show a still frame and an explanation in the asset gallery instead of a black rectangle; this browser has no decoder for those codecs, and the files remain intact and export normally.
- Save Video and Preview retain valid video when supplied audio cannot be prepared, with visible alerts; failed take-audio placement rolls back its additions without discarding the video. Audio processing uses the configured temp volume and avoids unnecessary copies.
- Corrupt audio only blocks windows using that source; empty, muted and zero-volume windows export video without manufacturing silent audio tracks. RF64 float WAVs now read back correctly, and digital silence stays silent in integer delivery.
- Reference chip dialogs save and close when their existing source is inactive, including later linked copies.
- Audio exports retain track balance when clips end, including mono dialogue mixed with stereo music; editor audio and exports share sample-accurate float mixing, float sidecars, and reported constant headroom protection.
- References covering the entire generation window survive every threshold; high Boundary Prompt thresholds retain the stronger section instead of a neighboring sliver.
- Fixed false project conflicts during multi-file import and replacement, preserved committed replacement media when cleanup fails, and named failed imports in gallery notifications.
- Sonder Save Bridge accepts a typed or existing **Target Folder** again. Picking or typing any label other than Root previously failed the run during prompt validation; the label is now created when the outputs register.
- The README states the released version, and no longer suggests the pack may be missing from the Registry.

## [0.4.0] - 2026-09-08

Registry users upgrading from 0.2.2 also receive the features listed under
0.3.0 below. Version 0.3.0 was released through Git; its Registry publication
failed. This release includes those features and the changes below.

### Removed
- Removed MiniMax H3 Base task-mode and first/last Guide setup controls and automatic alignment prose; the Base prompt format and Guides Bridge remain available.

### Added
- Reference lanes can be reordered. **Move Lane Up** and **Move Lane Down** sit
  in the lane header menu; lane order numbers the MiniMax H3 Picture, Video and
  Audio ordinals, so the move renumbers them and says what else changes with
  them, including that a Reference Selector naming a lane by number now points
  at the other lane.
- Staged Reference items can be split, with the razor tool or **Split Here**,
  the way clips, audio and prompt sections already are. Both halves keep
  identical staging, and a half running to scene end keeps following it.
- Dragging a Library member onto an already-staged Reference bar adds it to that
  item instead of refusing. The drag highlight now also respects the lane's
  declared model input, so a still image no longer looks like a valid landing on
  a Video reference lane.
- The toolbar now pairs labeled Model and Channels template controls, with a project-wide channel picker and a shortcut to Manage Channel Templates.
- Added links to Project-Sample, the LTX 2.3 example project hosted on Hugging Face.
- Reference recipes carry a **Prompt suffix** beside the existing prefix and
  per-member token, so a model format whose reference block is closed by a
  second label stays one recipe-owned definition. **LTX IC-LoRA Ingredients**
  now derives `Reference sheet: … Generated video:`, rendered identically by the
  Prompt Bridge `reference_prompt` output and a Reference Context chip, and
  lanes created before this change pick the suffix up on open.

### Changed
- Updated the MiniMax H3 example sampling defaults, dependency notes, and setup guidance.
- Large-project saves keep prompt history, queued render snapshots and asset provenance in separate immutable components. History updates reuse unchanged entries, and background cleanup protects active readers.
- Older projects migrate on their first edit with an exact backup; that first edit has a one-time migration cost. Copy the whole project folder, including `state/`, when moving a project.
- Gallery lists stay small while metadata search and inspection load provenance on demand. Nodes, generated takes, exports and single-asset responses retain complete metadata.
- Simplified shortcut help: Undo and Redo show their actions, and Ctrl+V reads “Paste”.
- The Reference lane panel's derived-prompt row names the two exits that can
  carry the text — a Reference Context chip and the Prompt Bridge output — and
  says whether a chip is attached, rather than claiming the text reaches the
  model when by default neither exit is live.
- **Reference Prompting** in Prompt Management now lists the recipe-derived
  prompt of every staged Reference, with its window verdict, attached-chip
  count, and the prefix and suffix the recipe contributes. It previously showed
  only formats' declared physical populations, so on the default Generic format
  it reported that nothing existed while a staged Reference was contributing
  text to the prompt being compiled.

### Fixed
- Clarified per-member prompt patterns in the Reference guide and tooltip, directing MiniMax H3 numbering to Prompt Context.
- The Reference Library's right-click **Add to timeline** action now runs and its menu dismisses with Escape or an outside click.
- Reference lane configuration preserves lane identity and checks known lane IDs so edits cannot silently retarget a reordered lane.
- Gallery metadata loads correctly for absolute project directories and ignores stale callbacks after switching projects.
- Export refusals remain visible when controls re-enable; retry clears the previous request error.
- Improve editor responsiveness during timeline export polling and coalesce repeated Guides Bridge and Driver Selector refreshes.
- Media drops that add lanes now create those lanes, the clip or audio track,
  extracted audio, and their link in one project write instead of two.
- Undo now reverses successful video, audio, and Driver drops from their exact
  canonical post-state; a concurrent edit that makes lane removal unsafe is
  refused instead of silently stranding media.
- Reduced render-cache maintenance delays when opening the editor or viewing cache usage, with reliable deferred cleanup after rendering finishes.
- Undo and Redo now queue behind in-flight project writes in request order instead of discarding the action, with durable waiting feedback and execution-time graph-undo suppression.
- Redo no longer reverts work done elsewhere while an Undo was in flight. The
  reverse action is now measured against the state the Undo asked for rather
  than the scene the server happened to return, so a take committed by a render,
  or an edit made in another window, survives instead of being quietly undone.
- An edit made straight after an Undo now lands on the lane it was aimed at.
  Video, audio, Driver, and Reference destinations keep their selected index
  when only contents moved; actual lane additions/removals retarget uniquely
  identifiable lanes and refuse ambiguous targets with a lane-specific message.
- Failed changes no longer wedge Undo or Redo: unusable history is removed by
  exact entry, and a shortcut that encounters one skips only that action and
  explains that the next press reaches the next available change. Skipping
  removes only the history entry; it leaves the scene content unchanged.
- Dropping an image onto the timeline during a queued Undo now creates its guide
  in queue order rather than racing ahead of the restore.
- An Undo whose outcome the server can no longer confirm — a lost response for a
  change that never committed, followed by a restart — no longer blocks every
  later edit to that scene. The editor refreshes from the server, explains that
  the earlier action could not be confirmed, and carries on.

## [0.3.0] - 2026-09-01

### Added
- Added a project-durable **Reference Library**: named Reference entities, each
  holding one or more image, video, or audio members, with a one-line
  Description, media-aware built-in tags alongside free-text custom ones,
  per-member image and video crops, audio and video source trims, and a focused
  editor that previews the full source beside the applied result. A tag
  describing content is universal — **Motion Reference** — while one naming a
  provider input slot carries its family, as **MiniMax H3 · Motion** does; every
  surface from the Library to the live graph Selector resolves both from the same
  declared label. An **Assets | References** switch opens the Library in both the
  fullscreen and mounted editors. Asset **Where Used**, Trash warnings, and
  permanent-deletion results now name Library memberships and identify which
  edges a deletion removes.
- Added scene-durable **Reference lanes**. Drop a Reference onto the timeline —
  including onto the ruler, which creates a lane the way clips and audio already
  do — and it occupies a range you can move, trim, hide, mute, or lock. A lane's
  ☰ icon opens a setup overlay that leads with the staged items, marks which one
  actually reaches the model for the current window, and shows the derived
  prompt so it can be read and copied before you override it. Lane headers name
  the recipe in use.
- Reference lanes assemble their members through **recipes**: segmented subject
  sequences, looped panel sheets, and equal-width strips, with built-in
  templates that fork into editable project recipes. A recipe owns output size
  (scene, native, or custom) plus a snap-to multiple, its frame grid, member cap,
  and prompt convention — and its grid, snap multiple, and sheet loop length can
  be pegged to the scene's model template or the render window instead of typed
  once. Reference items also author conditioning strength and temporal sequence
  length; video members serve their trimmed spans with streaming decode and
  resampling.
- Reference prompts take a per-member pattern with `{n}`, `{index}`, `{prompt}`
  and `{name}` placeholders, usable more than once, so a recipe can compose
  `<Subject 1> is a redhead woman, from <Picture 1>`. `{subject_n}`,
  `{picture_n}`, `{audio_n}` and `{speaker_n}` number the same entity
  identically on every lane, so an image lane and an audio lane staging one
  character agree.
- Added a project-wide **Reference Threshold**: a staged Reference is ignored
  for a render window that covers too little of its own span. Reference items
  show what a render will do with them — the item the current window sends to
  the model takes an accent bar, while one another item supersedes, or one the
  Threshold drops, is hatched with the reason. Queueing a batch warns when this
  changes whether a lane resolves between chunks, naming the lane, the number of
  chunks affected, and the remedy that applies.
- Added guarded Nodes 2.0 **Sonder Reference Selector**, **Sonder Reference
  Image Bridge**, **Sonder Reference Audio Bridge**, and **Sonder Reference
  Prompt Bridge** nodes. The Selector combines several compatible lanes into one
  stable, lane-ordered Reference set, with a lane dropdown, a status line, the
  staged tags, and hover descriptions on every socket. The bridges are
  type-homogeneous and their numbered blocks grow only to the staged or
  connected-slot ceiling; outputs a recipe does not drive are marked unused on
  both renderers, unstaged slots emit nothing, and a persistent canvas advisory
  appears when that would starve a required input.
- Added project-durable **Context chips** and canonical prompt documents across
  timeline prompt bars and the Prompt tool's Structured and Writing modes. Shot,
  Reference, Vocal Event, Prompt Link, and declarative Custom capabilities
  resolve from stable ids and the effective render window. A prompt section can
  open a new Shot and optionally stamp its cut time, relative to the render
  window, so the same Shot reads correctly whether you render the whole scene or
  one slice of it. Prompt text can cite a shot rather than hard-code its
  number — `@shot(...)` compiles to `[Shot 1]` and follows the marker when an
  earlier shot is added.
- Added immutable **Prompt Context profiles** (`generic@1`, MiniMax H3 Base, and
  MiniMax H3 Full Reference) with project-scoped semantic identities, exact live
  compile diagnostics, and enqueue-frozen prompts, Relay payloads, and setup
  manifests. A prompt format declares what a Reference contributes — its name,
  destination, placement, guidance, and bounded choices — and the editor reads
  those declarations rather than carrying its own copy of a provider's
  vocabulary, so switching formats changes the labels, help, and choices you
  see.
- Custom prompt formats can be authored in full: Reference prompt parts,
  physical populations, identity kinds, roles, contributions, and speaker
  policy, each behind its own disclosure. Formats can be forked, edited, and
  deleted; a format that cannot be deleted is dimmed and names the scenes,
  channel template, or Reference recipe still using it. A format can only be
  chosen alongside a channel template it targets, so pairing MiniMax H3 (full
  reference) with Standard channels is shown disabled rather than silently
  claiming a format whose requirements the channels cannot carry.
- Prompt formats declare **writing aids** — fixed syntax the editor inserts for
  you, with no model call involved. An aid with nothing left to decide inserts
  straight away, one with a single choice opens a submenu, and one needing
  several opens a small panel; each menu row previews the text it will insert.
  Select a line first and the aid wraps it: highlight a spoken line, pick
  Dialogue, and it comes back in the format's own syntax. Aids are offered only
  in the channels their format declares them for, so a soundscape or retention
  field does not list dialogue and camera aids, and custom formats can edit an
  existing aid's choices and channels rather than only setting them at creation.
  MiniMax H3's camera aid follows H3's own documented grammar — motion type plus
  optional amplitude and speed, across all twenty documented moves — while shot
  distance, composition, depth of field, and field of view are available to
  every format.
- Physical References carry the same prompt defaults an Identity does, so a
  Reference attached anywhere follows its own prompt text, preservation detail,
  summary, and handling instead of needing every field retyped on every chip.
  Whether a Reference contributes a prompt part at all is set once on the
  Reference; where that part lands stays per-attachment, and a chip stores only
  the fields you actually overrode.
- Added project-unique **`@handles`**. Typing `@KWoman` in any prompt field
  compiles to the active format's label and is marked live so you can see it
  resolve. Because it is ordinary text it survives copy, cut, and paste, and
  prose can name a handle that does not exist yet, wiring itself up when you
  create it. `@` completion is offered in every prompt field. An `@` that is not
  one of your handles — an email address included — is left exactly as written.
- **Writing mode** now shows what each attached Reference contributes, as prose,
  under the channel it is staged in, so you can read the sentence your
  References will produce beside the sentence you are writing. That includes
  channels you have not written in yet, which is where most of a Reference's
  output usually goes; a capability that routes to a channel but resolves to
  nothing says so, and says which one. A contribution can be copied out as text
  you own, using live `@handles` wherever possible.
- Writing mode now speaks channels. A line like `summary:` starts that channel
  and `---` still splits sections, so a whole model output can be pasted in and
  arranges itself. Previously every word in a draft landed in the Visual
  channel.
- Prompt channels are now a project-wide **template** rather than a fixed three.
  Pick one in Settings > Prompts: **Standard** (one plain channel and the
  new-project default), **Visual + Speech + Sound** (the previous three), or
  **MiniMax H3** in base and full-reference form. Each channel carries its own
  authoring guidance, and each template owns whether its field names are
  written. Switching asks first and says what it is about to rewrite, across
  every scene — text in channels the new template does not use is collapsed into
  the first channel under its old channel name, visible and movable, and
  switching back puts it where it was.
- Channel templates have their own Settings catalog. Built-ins are read-only and
  offer **Save as Custom**; custom templates persist independently of the project
  using them and support new, copy, edit, delete, and default-for-new-project
  actions, covering channel keys and headers, guidance, shot-marker placement,
  field-name policy, separators, and scene-global mode.
- The scene-global prompt is per channel too, so a style opening can sit at the
  head of the description rather than ahead of the whole prompt. Each prompt
  section chooses which global channels it takes; a global channel is written
  once, and only if some section in the render actually takes it. Templates that
  turn per-channel globals off get a single global box written ahead of
  everything, and switching either way keeps the text.
- **MiniMax H3 (full reference)** carries H3's six reference-bearing sections and
  is driven by Reference lanes. Set a Reference lane to Pictures, Videos, or
  Audio and drop a Reference in, and it feeds the model — there is no separate
  step that registers the lane. Lane order decides which is Picture 1; to leave
  one out, hide the lane or mute the item. Picture, Video, and standalone Audio
  populations flow through the generic Reference Selector and media-typed
  bridges, and video is served as a 24 fps IMAGE sequence on the `17n+5` frame
  grid.
- **MiniMax H3** (base) carries the three core fields for text- and
  keyframe-driven generation, with a setup authored in the Prompt tool: pick the
  task mode — T2VA, I2VA, FL2VA, L2VA — and bind first- and last-frame Guide
  anchors. **Treat this setup as provisional: it is superseded and will change.**
  Placing a Guide on the timeline and driving ComfyUI's own Add Guide for MiniMax
  H3 node from the Guides Bridge reaches the same first- and last-frame result
  far more directly, and is the route to prefer. Do not build on the anchor
  binding.
- The **Masks Bridge** can now compile the generation window straight into hard
  video and audio latent noise masks. Wire each half of a separated AV latent
  together with its VAE, and feed the two new mask outputs to **Set Latent Noise
  Mask** — no retyped frame rate, no seconds round-trip, and the context frames
  outside the window are kept exactly. Geometry is read from the VAE, so it is
  correct on LTX, MiniMax H3, and Wan with no per-model setting. On LTX, a graph
  that also uses guides or a start image should drive kjnodes'
  `LTXVAudioVideoMask` from the four time outputs instead. Note that a mask
  replaces rather than composes, so it overwrites any pin a start-image or
  continuation node set upstream.
- Added a second example workflow, **Sonder MiniMax H3 References**: a
  ready-wired graph in which Reference lanes reach MiniMax H3 through the
  Reference Selector and the Image and Audio bridges, keyframes arrive as first-
  and last-frame guides through the Guides Bridge, and the Masks Bridge writes
  latent noise masks so part of a window can be regenerated in place. Both
  example workflows are linked from the README.

### Changed
- **Visual + Speech + Sound now always emits `[VISUAL]:`, `[SPEECH]:`, and
  `[SOUNDS]:` field names, including for existing projects whose Channel Labels
  toggle was off.** The project-level toggle has been removed. Standard remains
  unlabelled, both MiniMax templates remain labelled, and queued jobs replay
  their frozen setting. Prompts from affected projects will compile differently
  than they did in 0.2.2.
- New projects start with **Standard** channels — one plain field — rather than
  the three Visual/Speech/Sound channels. Existing projects are unchanged.
- Timeline prompt bars now show one remembered active channel with indicators
  for the non-empty channels that are hidden, rather than every channel's
  textarea at once, while retaining all channel editors, carets, undo state, and
  one host-owned attachment registry.
- **Prompt Relay** and live Editor execution now compile through the same
  project-aware Prompt Context compiler used by preview and enqueue, with
  demand-gated blocking diagnostics instead of silent blank prompts.
- New queue jobs carry an explicit `prompt_context_v1` envelope with complete
  Prompt Context, template, and Reference freezes, including the resolved
  channel template and its label policy, so later preset or catalog edits cannot
  rewrite pending work. Jobs queued by 0.2.2 replay through an isolated
  frozen-only composer and keep their original behavior.

### Fixed
- Generated video no longer starts on wrong content when the render window has
  to be rounded up to the model's frame rule. The rounded-up tail was filled
  with digital silence, and generation frequently keeps those filler frames
  rather than regenerating them — always when a channel is frozen, and whenever
  the window carries post-context — so the silence reached the model as if it
  were real recording. The tail now mirrors the end of the window's own audio.
- An unapplied writing draft could be discarded without warning. Applying a
  draft left behind an emptied record stamped with the current time, and those
  records competed for the same forty slots as real ones — so enough applied
  scenes would silently evict the one draft still holding unwritten work. The
  emptied records are now dropped instead of hoarding a slot.
- Writing drafts no longer overwrite each other between editor windows. Saving
  or applying a draft rewrote the whole set of drafts from whatever snapshot
  that window last read, reverting any draft another window had changed since;
  each draft is now written on its own.
- **Reset from sections** in Writing mode no longer throws your draft away. It
  keeps a copy first and offers **Restore draft**, so the one control available
  when Apply is locked is no longer the one that destroys unapplied work. The
  copy survives a browser reload and is dropped once you Apply.
- Scene Undo and Redo now reverse only their own acknowledged edit through a
  conflict-checked three-way merge, preserving concurrent generated takes and
  other unrelated work while refusing unverifiable or genuinely conflicting
  history.
- Large projects no longer stall on save and conflict handling. Project-version
  conflicts return only the fields needed to heal instead of serializing every
  scene and asset, and project saves reuse one exact pretty-JSON serialization
  for both disk and compatibility state while cleaning up failed temporary
  writes.
- Prompt fields no longer leak keystrokes into the timeline or the graph. Space,
  arrows, deletion, and undo were stopped only after LiteGraph's own
  document-level handlers had already seen them, so typing in a prompt could
  scrub playback or undo a graph edit. The guard also covers ComfyUI builds
  whose undo capture runs before extension listeners.
- Enter, Escape, and Backspace pressed while an IME candidate window is open now
  reach the IME instead of committing or discarding the prompt.
- Pasting into the fullscreen editor background no longer reaches the hidden
  graph behind it. Fullscreen now owns background paste through the shared
  keyboard registry while preserving native paste inside prompt fields.
- The external-links setting no longer shows a garbled ellipsis while its server
  value loads.

## [0.2.2] - 2026-08-13

### Fixed
- Saved videos keep every rendered frame when the workflow also supplies audio.
  Generated audio is often a fraction of a second shorter than the video, and
  ffmpeg was ending the file at the audio instead — dropping the last frame or
  two. Chained renders then read that missing frame as black at the start of
  each new segment, which showed up as a hard seam between clips.

## [0.2.1] - 2026-08-03

### Added
- Added a **MiniMax H3** model template: 24 fps, multiple-of-32 dimensions, and
  `17k+5` frame counts.

## [0.2.0] - 2026-08-01

### Added
- Recent ComfyUI builds now expose the native V3 Metadata Collector with
  heterogeneous Autogrow inputs while retaining the established executable V1
  node.

### Changed
- Metadata Collector naming now keeps the established V1 node as **Sonder
  Metadata Collector** and labels the native V3 Autogrow entry **Sonder
  Metadata Collector Nodes 2.0**.
- Prompt text now saves when a field loses focus, so clicking away from a
  timeline prompt bar keeps the edit instead of requiring Enter. Esc, Cancel,
  and Delete remain the ways to throw an edit away.

### Fixed
- Save Bridge now publishes generated files durably while retaining native Save
  Image staging previews for a bounded 60-second grace period, preventing
  finalization-time `/api/view` 404s without delaying asset registration.
- Sonder Editor now uses one renderer-stable DOM surface for both project
  creation and the dormant UI, so Nodes 2.0 can show the Create action and
  shrink scrollable Assets, Preview, and Queue modules to the saved node size.
- Save Video and Preview Video graph players now follow their live host-node
  width in both renderers instead of retaining their creation width.
- Sonder Editor now cold-loads its saved project UI under Nodes 2.0 by waiting
  for workflow widget restoration before committing visibility and node size.
- Gallery-to-canvas drops now register nested input paths with ComfyUI's loader
  combo so Nodes 2.0 displays them as imported assets, and videos fall back to
  the core Load Video node when Video Helper Suite is unavailable.
- Post-save asset refreshes now coalesce per browser window and use read-only
  registry reads, avoiding duplicate synchronization scans and summary-request
  abort churn while preserving explicit discovery and repair.

## [0.1.1] - 2026-07-27

### Added
- Added shared frontend project-source resolution for direct wires, typed
  pass-through/reroute chains, and current KJNodes Set/Get scopes.
- README now carries a 90-second overview video and three technique clips —
  Prompt Relay, Guides, and IC-LoRA motion transfer — from a showcase project.

### Changed
- Rewrote the Registry and Manager listing description in plain language that
  names what the editor does, replacing the "NLE-style" framing.

### Fixed
- Sonder Editor now skips unused timeline-frame, direct-guide, and audio
  materialization while preserving project, queue, bridge, and metadata
  context.
- Guide **Set Selection In/Out** actions now use the same two-stage manual
  endpoint workflow as toolbar and shortcut entry.
- Animatic video suppression is now ephemeral and no longer overwrites durable
  lane visibility when the mode is toggled or a scene changes.
- Save Bridge restores its serialized target-folder field after workflow load
  without invoking the widget callback or dirtying the graph.
- Bridge asset-arrival notices now compare asset identities per execution
  settlement instead of relying on total counts.

## [0.1.0] - 2026-07-22

### Added
- Initial public release of **Sonder Editor**.
- Project documentation and an example LTX 2.3 workflow.

### Notes
- Requires ComfyUI and `ffmpeg` (see README). `torch`/`torchaudio` are provided
  by ComfyUI and are intentionally excluded from this pack's requirements.
