// Inline styles for the Controls panel (SDK v2 Phase 4), from editor_theme.js
// tokens only. Rows put each setting on one line; Cards give each one a card.
// The group header matches the Asset Gallery's folder header (SR-010): a small
// bordered toggle, a pointer, the name and a count.
import { EDITOR_COLORS as COLORS, FONT, RADIUS, SPACE, TYPE } from "./editor_theme.js";

// The gallery's disclosure toggle is an 18px square (shared_asset_gallery.js).
const TOGGLE_SIZE = SPACE.s4 + 2;

// Cards in one grid row share its height (the tallest card's), their content
// centred, so a row of cards reads as one band.
export const bodyCss = cards => (cards
    ? `display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:${SPACE.s1 + 2}px;align-items:stretch;`
    : `display:flex;flex-direction:column;gap:0;`);

export const rowCss = ({ cards, wide }) => (cards
    ? `display:flex;flex-direction:column;justify-content:center;gap:${SPACE.s1}px;min-width:0;position:relative;box-sizing:border-box;`
        + `padding:${SPACE.s1 + 2}px ${SPACE.s2}px;background:${COLORS.panelRaised};border:1px solid ${COLORS.border};`
        + `border-radius:${RADIUS.r3}px;${wide ? "grid-column:1 / -1;" : ""}`
    : `display:flex;flex-direction:column;gap:2px;min-width:0;position:relative;box-sizing:border-box;`
        + `padding:${SPACE.s1}px 2px;border-bottom:1px solid ${COLORS.borderSoft};`);

// A row ticked "In this choice" while Manage edits a Modes choice: a tint
// layered over the row's background, and an inset accent edge on the left.
export const inChoiceTint = `linear-gradient(${COLORS.selection},${COLORS.selection})`;
export const inChoiceEdge = `inset 2px 0 0 ${COLORS.selectionBorder}`;

// The label/control line. Rows: one line, label left, control right (the
// label column ellipsizes and keeps the full name in its title). Cards: the
// label above the control, except an on/off setting, which stays on one line.
export const lineCss = ({ cards, stacked, inline }) => {
    if (cards && !inline) return `display:flex;flex-direction:column;gap:${SPACE.s1}px;min-width:0;`;
    if (stacked) return `display:flex;flex-direction:column;gap:${SPACE.s1}px;min-width:0;`;
    return `display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.25fr);gap:${SPACE.s1}px ${SPACE.s3}px;align-items:center;min-width:0;`
        + (cards ? "grid-template-columns:minmax(0,1fr) auto;" : "");
};

export const labelCss = cards => `display:flex;align-items:center;gap:${SPACE.s1 + 1}px;min-width:0;`
    + `color:${cards ? COLORS.textDim : COLORS.textSecondary};font-size:${cards ? TYPE.t11 : TYPE.t12}px;`;

export const labelTextCss = "overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;";

export const controlCss = ({ cards, alignEnd }) => `display:flex;gap:${SPACE.s1}px;align-items:center;min-width:0;`
    + (alignEnd && !cards ? "justify-content:flex-end;" : "");

export const inputCss = `width:100%;min-width:0;box-sizing:border-box;border:1px solid ${COLORS.border};`
    + `border-radius:${RADIUS.r2}px;background:${COLORS.panelMuted};color:${COLORS.text};`
    + `font:${TYPE.t11}px ${FONT.sans};padding:3px ${SPACE.s1 + 2}px;font-variant-numeric:tabular-nums;`
    + "box-shadow:inset 0 1px 0 rgba(255,255,255,0.03);";

export const numberInputCss = cards => inputCss + (cards ? "" : "width:76px;flex:0 0 auto;text-align:right;");
export const seedInputCss = inputCss + "flex:1 1 auto;";
export const modeSelectCss = inputCss + "width:96px;flex:0 0 auto;cursor:pointer;";

// A seed's field and its ▴/▾ steps form one group (Hardening Phase 10, I5). In
// Cards the group takes the card's whole width, like every other card's field,
// and the mode select sits under it, also full width. A fixed 96 px select beside
// the field used to leave it about 20 px in a 160 px card, and even a select that
// wrapped only when narrow made the field shrink as the card grew (81 px in a
// 221 px card against 121 px in a 161 px one, measured live). In Rows the group
// is transparent, so the Phase 5 layout is unchanged.
export const seedFieldCss = cards => (cards
    ? `display:flex;align-items:stretch;gap:${SPACE.s1}px;flex:1 1 100%;min-width:0;`
    : "display:contents;");
export const seedControlCss = cards => (cards ? `flex-wrap:wrap;row-gap:${SPACE.s1}px;` : "");
export const seedModeSelectCss = cards => (cards
    ? inputCss + "flex:1 1 100%;cursor:pointer;"
    : modeSelectCss);
// The seed's up and down buttons: a narrow pair stacked beside its field.
export const seedStepsCss = "display:inline-flex;flex-direction:column;flex:0 0 auto;align-self:stretch;";
export const seedStepCss = `flex:1 1 0;min-height:0;width:18px;padding:0;border:1px solid ${COLORS.border};`
    + `background:${COLORS.panelMuted};color:${COLORS.textSecondary};font:${TYPE.t10}px ${FONT.sans};line-height:1;cursor:pointer;`;
export const seedStepUpCss = seedStepCss + `border-radius:${RADIUS.r2}px ${RADIUS.r2}px 0 0;border-bottom-width:0;`;
export const seedStepDownCss = seedStepCss + `border-radius:0 0 ${RADIUS.r2}px ${RADIUS.r2}px;`;

export const noteCss = `font-size:${TYPE.t11}px;line-height:1.45;color:${COLORS.textDim};overflow-wrap:anywhere;margin:0;`;

// A standalone note: an instruction for the whole workflow or its group.
// The frame holds an optional title header (a first-line heading or bold line)
// above the note's body, so a collapsed note keeps its strip.
export const standaloneNoteCss = `font-size:${TYPE.t11}px;line-height:1.5;color:${COLORS.textSecondary};overflow-wrap:anywhere;`
    + `padding:${SPACE.s1 + 2}px ${SPACE.s2}px;background:${COLORS.accentSoft};border-left:2px solid ${COLORS.accentLo};`
    + `border-radius:0 ${RADIUS.r2}px ${RADIUS.r2}px 0;display:flex;flex-direction:column;gap:${SPACE.s1}px;`;
export const standaloneNoteBodyCss = "overflow-wrap:anywhere;min-width:0;";
export const noteHeaderCss = `display:flex;align-items:center;gap:${SPACE.s1 + 2}px;min-width:0;user-select:none;`;
export const noteTitleCss = `font-size:${TYPE.t11}px;font-weight:${TYPE.fwBold};color:${COLORS.text};`
    + "line-height:1.35;overflow-wrap:anywhere;min-width:0;";

export const tagCss = `font-size:${TYPE.t10 - 1}px;font-weight:${TYPE.fwBold};letter-spacing:0.04em;text-transform:uppercase;`
    + `color:${COLORS.textDim};border:1px solid ${COLORS.border};border-radius:${RADIUS.r1}px;padding:0 ${SPACE.s1}px;`
    + "line-height:1.5;flex:0 0 auto;";

export const changedDotCss = `width:6px;height:6px;border-radius:50%;background:${COLORS.warningBorder};flex:0 0 auto;`;

export const groupCss = `display:flex;flex-direction:column;grid-column:1 / -1;margin-top:${SPACE.s1 + 2}px;min-width:0;`;

export const groupHeaderCss = `display:flex;align-items:center;justify-content:space-between;gap:${SPACE.s2}px;`
    + `padding:5px ${SPACE.s2}px;border-radius:${RADIUS.r3}px;background:${COLORS.panelRaised};color:${COLORS.textSecondary};`
    + `font-size:${TYPE.t10}px;font-weight:${TYPE.fwBold};cursor:pointer;user-select:none;`;

export const groupToggleCss = `width:${TOGGLE_SIZE}px;height:${TOGGLE_SIZE}px;border-radius:${RADIUS.r2}px;`
    + `border:1px solid ${COLORS.border};background:${COLORS.panelRaised};color:${COLORS.textSecondary};cursor:pointer;`
    + `font-size:${TYPE.t10}px;line-height:1;padding:0;flex:0 0 auto;font-family:${FONT.sans};`;

export const groupContentCss = cards => `padding-top:${cards ? SPACE.s1 + 2 : 2}px;min-width:0;` + bodyCss(cards);

export const countCss = `color:${COLORS.textDim};font-size:${TYPE.t10}px;font-weight:${TYPE.fwMed};font-variant-numeric:tabular-nums;`;

export const searchCss = inputCss + `flex:1 1 auto;padding:${SPACE.s1}px ${SPACE.s2}px;`;

// The discreet hidden-Advanced line: its only in-panel switch.
export const quietLineCss = `align-self:flex-start;background:none;border:0;padding:0;cursor:pointer;`
    + `font:${TYPE.t10}px ${FONT.sans};color:${COLORS.textMuted};text-align:left;`;

export const linkCss = `background:none;border:0;padding:0;cursor:pointer;font:${TYPE.t10}px ${FONT.sans};color:${COLORS.textDim};`;
// The group header's menu button: a glyph, so it gets a real hit area.
export const groupMenuCss = `background:none;border:0;border-radius:${RADIUS.r1}px;cursor:pointer;color:${COLORS.textDim};`
    + `font:${TYPE.fwBold} ${TYPE.t14}px ${FONT.sans};line-height:1;padding:0 ${SPACE.s1}px ${SPACE.s1}px;min-width:${SPACE.s5}px;`;
