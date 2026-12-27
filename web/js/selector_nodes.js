import { app } from "/scripts/app.js";
import { firstPromotedTarget, graphsOf, nodesOf } from "./control_bindings.js";

const EXT_NAME = "sonder.selector";
const TARGET_SELECTOR = "SonderSelector";

const arraysEqual = (left, right) => {
    if (left.length !== right.length) return false;
    for (let index = 0; index < left.length; index += 1) {
        if (left[index] !== right[index]) return false;
    }
    return true;
};

const parseChoiceList = (text) =>
    String(text || "")
        .split(/\r?\n/)
        .map((value) => value.trim())
        .filter(Boolean);

// Match the frontend's first consumer. Instances share options, never picks.
function updatePromotedChoices(graphs, choices) {
    if (!choices.size) return;
    for (const graph of graphs) {
        for (const host of nodesOf(graph)) {
            if (!host.subgraph || !host.getWidgetFromSlot) continue;
            for (const input of host.inputs || []) {
                const target = firstPromotedTarget(host, input.name);
                const items = target?.input === "choice" && choices.get(target.node);
                if (!items) continue;
                try {
                    const widget = host.getWidgetFromSlot(input);
                    if (widget && !arraysEqual(widget.options?.values || [], items)) {
                        widget.options = { ...widget.options, values: [...items] };
                    }
                } catch {
                    // Some frontend versions expose read-only promoted widgets.
                }
            }
        }
    }
}

function linked(node, name) {
    return node.inputs?.some(input =>
        (input.widget?.name ?? input.name) === name && input.link != null);
}

function applyChoices(node, items, promoted) {
    const choice = node.widgets?.find(widget => widget.name === "choice");
    if (!choice) return;
    const values = items.length ? items : [""];
    choice.options ||= {};
    if (!arraysEqual(choice.options.values || [], values)) {
        // After refresh the previous array belongs to the shared definition.
        choice.options.values = [...values];
    }
    if (node.graph?.rootGraph && node.graph.rootGraph !== node.graph && linked(node, "choice") && !linked(node, "choice_list")) {
        promoted.set(node, values);
    }
}

function restoreChoices(root) {
    const graphs = graphsOf(root);
    const promoted = new Map();
    for (const graph of graphs) {
        for (const node of nodesOf(graph)) {
            if (node.type !== TARGET_SELECTOR || linked(node, "choice_list")) continue;
            const list = node.widgets?.find(widget => widget.name === "choice_list");
            if (list) applyChoices(node, parseChoiceList(list.value), promoted);
        }
    }
    updatePromotedChoices(graphs, promoted);
}

app.registerExtension({
    name: EXT_NAME,

    refreshComboInNodes() {
        restoreChoices(app.rootGraph || app.graph);
    },

    afterConfigureGraph(_missingNodeTypes, _app, { graph } = {}) {
        restoreChoices(graph || app.rootGraph || app.graph);
    },

    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== TARGET_SELECTOR) return;

        const originalOnNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            const result = originalOnNodeCreated?.apply(this, arguments);
            const node = this;
            const choiceWidget = node.widgets?.find((widget) => widget?.name === "choice");
            const listWidget = node.widgets?.find((widget) => widget?.name === "choice_list");
            if (!choiceWidget || !listWidget) return result;

            let previousItems = [];

            // Dynamic combo behavior adapted from wakaura-asaho/comfyui-dynamic-selector.
            const updateCombo = () => {
                const items = parseChoiceList(listWidget.value);
                if (arraysEqual(items, previousItems)) return;

                previousItems = [...items];
                const promoted = new Map();
                applyChoices(node, items, promoted);
                if (promoted.size) updatePromotedChoices(graphsOf(node.graph.rootGraph), promoted);

                if (!items.includes(choiceWidget.value)) {
                    choiceWidget.value = items[0] || "";
                }

                choiceWidget.callback?.call(choiceWidget, choiceWidget.value);
                app.graph?.setDirtyCanvas?.(true, true);
            };

            const originalListCallback = listWidget.callback;
            listWidget.callback = function () {
                const callbackResult = originalListCallback?.apply(this, arguments);
                updateCombo();
                return callbackResult;
            };

            requestAnimationFrame(updateCombo);
            return result;
        };
    },
});
