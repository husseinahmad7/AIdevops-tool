"use strict";

const stages = [
  {
    gate: "Review before execution",
    blue: "Serving",
    green: "Planned",
    blueDescription: "Keeps serving traffic",
    greenDescription: "Ready to stage",
    description: "Review the exact plan on your host. Blue keeps serving while the sealed green release waits for authorization.",
  },
  {
    gate: "Authorized plan admitted",
    blue: "Serving",
    green: "Staged",
    blueDescription: "Still handling requests",
    greenDescription: "Contracts checked",
    description: "After host authorization, the runner starts green alongside blue. It checks readiness and your version or asset expectations before moving traffic.",
  },
  {
    gate: "Observe the routed release",
    blue: "Draining",
    green: "Serving",
    blueDescription: "Retires after verification",
    greenDescription: "Routes and contracts checked",
    description: "Traffic moves to green. The runner checks routed responses and service health during the soak period before retiring blue.",
  },
];

const recovered = {
  gate: "Rollout failed · Recovery verified",
  blue: "Serving",
  green: "Failed",
  blueDescription: "Previous route restored",
  greenDescription: "Worker lost its heartbeat",
  description: "A worker fails its health check after the switch. In this example, the runner restores and verifies blue. The rollout stays marked failed.",
};
const recoveryButton = document.getElementById("show-recovery");
const generationMap = document.getElementById("generation-map");
const tabs = [...document.querySelectorAll("[role=tab]")];
const panel = document.getElementById("stage-description");
function selectStage(index, focus = false, showRecovery = false) {
  const stage = showRecovery ? recovered : stages[index];
  tabs.forEach((tab, position) => {
    tab.setAttribute("aria-selected", String(position === index));
    tab.tabIndex = position === index ? 0 : -1;
  });
  generationMap.dataset.stage = showRecovery ? "recovered" : String(index);
  recoveryButton.textContent = showRecovery ? "Show a successful switch" : "What if a check fails?";
  document.getElementById("gate-label").textContent = stage.gate;
  document.getElementById("blue-badge").textContent = stage.blue;
  document.getElementById("green-badge").textContent = stage.green;
  document.getElementById("blue-description").textContent = stage.blueDescription;
  document.getElementById("green-description").textContent = stage.greenDescription;
  panel.textContent = stage.description;
  panel.setAttribute("aria-labelledby", tabs[index].id);
  if (focus) tabs[index].focus();
}

recoveryButton.hidden = false;
recoveryButton.addEventListener("click", () => {
  selectStage(2, false, generationMap.dataset.stage !== "recovered");
});

tabs.forEach((tab, index) => {
  tab.addEventListener("click", () => selectStage(index));
  tab.addEventListener("keydown", (event) => {
    let next;
    if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
    if (event.key === "ArrowLeft") next = (index + tabs.length - 1) % tabs.length;
    if (event.key === "Home") next = 0;
    if (event.key === "End") next = tabs.length - 1;
    if (next !== undefined) {
      event.preventDefault();
      selectStage(next, true);
    }
  });
});

const copyButton = document.getElementById("copy-command");
if (navigator.clipboard && window.isSecureContext) {
  copyButton.hidden = false;
  copyButton.addEventListener("click", async () => {
    const status = document.getElementById("copy-status");
    try {
      await navigator.clipboard.writeText(document.getElementById("setup-commands").textContent);
      status.textContent = "Setup commands copied.";
    } catch {
      status.textContent = "Clipboard unavailable. Select the commands above to copy them.";
    }
  });
}
