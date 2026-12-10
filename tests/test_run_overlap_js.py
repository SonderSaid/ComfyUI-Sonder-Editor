"""Run cutoff Phase 2, Part 2.5: the overlap notice on the page.

`run_cutoff.js` says what its surface is, names the live runs an edit was made before,
and tells each run's overlap once. The server's half is `test_run_overlap.py`.
"""
from pathlib import Path

from server import sdk_runs, write_request

from test_run_cutoff_js import JS, _run

TELL = """
ready();
const notes = [];
cut.installOutcomeTeller(check, (title, detail, source) => notes.push([title, detail, source]));
const overlap = (submission, kinds) => deliver({ type: "cutoff_overlap", submission, prompt_id: "pr", kinds });
"""


def test_each_kind_says_what_is_in_the_run():
    (words,) = _run("""
const say = (kinds, surface) => { const { title, detail } = cut.overlapText(kinds, surface); return [title, detail]; };
out.push({
    window: say(["window"]), app: say(["app"], "canvas"), client: say(["client"], "tab"), repair: say(["repair"]),
    after: say(["after_click"]), unknown: say(["unknown"]), both: say(["app", "window"]),
    three: say(["window", "client", "app"]), mixed: say(["after_click", "repair", "unknown", "window"]),
    appWindow: say(["window"], "app"), appAfter: say(["after_click"], "app"),
    nothing: say([]), later: say(["something_new"]),
});
""")
    sure, unsure = "Later changes are in this run", "Later changes may be in this run"
    assert words["window"] == [sure, "Changes saved in another window after you pressed Run are in this run."]
    assert words["app"][1] == "Changes saved in the Sonder App after you pressed Run are in this run."
    assert words["client"][1] == "Changes saved by another program after you pressed Run are in this run."
    assert words["repair"][1] == "The project was repaired after you pressed Run; this run uses the repaired project."
    assert words["after"][1] == "An edit you made after pressing Run is in this run."
    assert words["unknown"] == [unsure, "This run may include changes saved elsewhere after you pressed Run."]
    assert words["both"][1] == ("Changes saved in another window and in the Sonder App after you pressed Run "
                                "are in this run.")
    assert words["three"][1] == ("Changes saved in another window, in the Sonder App and by another program "
                                 "after you pressed Run are in this run.")
    assert words["mixed"] == [
        sure,
        "Changes saved in another window after you pressed Run are in this run. The project was repaired after you pressed Run; this run uses the repaired project. "
        "An edit you made after pressing Run is in this run. Changes saved elsewhere may be in it too."]
    assert words["appWindow"][1] == "Changes saved in another window after you pressed Generate are in this run."
    assert words["appAfter"][1] == "An edit you made after pressing Generate is in this run."
    assert words["nothing"] == ["", ""] and words["later"] == ["", ""]


def test_every_kind_the_server_sends_has_words():
    kinds = [getattr(sdk_runs, name) for name in dir(sdk_runs) if name.startswith("OVERLAP_")]
    assert len(kinds) == 6
    (titles,) = _run(f"out.push({kinds!r}.map((kind) => cut.overlapText([kind]).detail));")
    assert all(titles) and len(set(titles)) == 6


def test_a_run_is_told_once_and_each_run_is_told():
    (notes,) = _run(TELL + """
overlap("s1", ["window"]);
overlap("s1", ["window"]);               // restated when the channel resumes
overlap("s2", ["window"]);
overlap("s3", []);
overlap("", ["window"]);
deliver({ type: "cutoff_overlap", submission: "s4" });
out.push(notes);
""")
    sentence = "Changes saved in another window after you pressed Run are in this run."
    title = "Later changes are in this run"
    # One source, so repeated runs replace one toast instead of stacking.
    assert notes == [[title, sentence, "run-cutoff-overlap"]] * 2


def test_a_later_pin_of_the_run_tells_what_it_adds():
    (notes,) = _run(TELL + """
overlap("s1", ["unknown"]);
overlap("s1", ["unknown", "window"]);    // its second project
overlap("s1", ["unknown", "window"]);
out.push(notes.map(([title]) => title));
""")
    assert notes == ["Later changes may be in this run", "Later changes are in this run"]


def test_the_told_runs_are_bounded_and_the_teller_can_be_removed():
    (count, kept, after) = _run(TELL + """
for (let i = 0; i < 400; i += 1) overlap(`x${i}`, ["window"]);
out.push(notes.length);
overlap("x399", ["window"]);             // still remembered
overlap("x150", ["window"]);             // the newest 256 are: 144 to 399
overlap("x143", ["window"]);             // forgotten
out.push(notes.length);
const more = [];
const stop = cut.installOutcomeTeller(check, (title) => more.push(title));
stop();
overlap("fresh", ["window"]);
out.push(more);
""")
    assert count == 400 and kept == 401 and after == []


def test_removing_the_teller_stops_both_notices():
    (subscribed, left) = _run("""
const live = { outcome: 0, overlap: 0 };
const fake = { surface: "", takeUntold: () => [],
    onOutcome: () => { live.outcome += 1; return () => { live.outcome -= 1; }; },
    onOverlap: () => { live.overlap += 1; return () => { live.overlap -= 1; }; } };
const stop = cut.installOutcomeTeller(fake, () => {});
out.push({ ...live });
stop();
out.push({ ...live });
""")
    assert subscribed == {"outcome": 1, "overlap": 1} and left == {"outcome": 0, "overlap": 0}


def test_a_failing_notice_is_contained():
    (text,) = _run("""
ready();
cut.installOutcomeTeller(check, () => { throw new Error("no toast"); });
deliver({ type: "cutoff_overlap", submission: "s1", prompt_id: "", kinds: ["window"] });
out.push("alive");
""")
    assert text == "alive"


def test_the_hello_names_the_surface():
    (plain, named) = _run("""
out.push(sentOf("cutoff_hello")[0].surface ?? null);
const other = cut.createRunCutoff({ socketFactory: FakeWS, now, mintId, log: () => {}, surface: "app",
    setTimer: () => 0, clearTimer: () => {} });
other._start();
await Promise.resolve();
out.push([sockets[1].sent[0].surface, other.surface]);
""")
    assert plain is None and named == ["app", "app"]


def test_a_write_names_the_runs_its_edit_was_made_before():
    (none, before, after, ended) = _run("""
ready();
const early = check.open({ projectId: "Proj", label: "drag" });
const named = (handle) => handle.headers()["X-Sonder-Edit-Before"] ?? null;
out.push(named(early));
const one = check.seal({ withId: true }).submission;
const between = check.open({ projectId: "Proj", label: "edit" });
const two = check.seal({ withId: true }).submission;
const late = check.open({ projectId: "Proj", label: "late" });
out.push([named(early) === `${one},${two}`, named(between) === two]);
out.push(named(late));
deliver({ type: "cutoff_ended", submission: one });
out.push([named(early) === two]);
""")
    assert none is None and before == [True, True] and after is None and ended == [True]


def test_a_run_whose_hold_reached_its_limit_is_still_named_until_it_ends():
    (within, past, after, ended) = _run("""
ready();
const early = check.open({ projectId: "Proj", label: "drag" });
const named = (handle) => handle.headers()["X-Sonder-Edit-Before"] ?? null;
const one = check.seal({ withId: true }).submission;
out.push(named(early) === one);
for (const t of timers.filter((t) => t.ms === 60_000)) t.fn();
const late = check.open({ projectId: "Proj", label: "late" });
out.push(named(early) === one);
out.push(named(late));
deliver({ type: "cutoff_ended", submission: one });
out.push(named(early));
""")
    assert within is True and past is True and after is None and ended is None


def test_the_named_runs_stay_within_what_the_server_takes():
    (value,) = _run("""
ready({ ids: Array.from({ length: 12 }, (_, i) => `c1.0123456789ab.${i + 1}.0badcafe`) });
const early = check.open({ projectId: "Proj", label: "drag" });
for (let i = 0; i < 11; i += 1) check.seal({ withId: true });
out.push(early.headers()["X-Sonder-Edit-Before"]);
""")
    named = write_request.parse_before(value)
    assert len(named) == write_request.MAX_BEFORE
    assert named[-1] == "c1.0123456789ab.11.0badcafe"  # the newest are kept


def test_every_page_installs_the_teller_with_its_surface():
    extension = (JS / "extension.js").read_text(encoding="utf-8")
    tab = (JS / "tab_entry.js").read_text(encoding="utf-8")
    assert extension.count('surface: "canvas"') == 1
    assert tab.count('surface: "app"') == 1 and tab.count('surface: "tab"') == 1
    for text, count in ((extension, 1), (tab, 2)):
        assert text.count("notifyWarning(title, { detail, source })") == count
