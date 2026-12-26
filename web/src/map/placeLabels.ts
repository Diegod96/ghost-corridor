// MapLibre positions each marker at its geographic anchor. Only move its text,
// keeping the pin and its hit target fixed as the camera changes.
export function placeLabels(canvas: HTMLElement) {
  const panel = canvas.closest(".app-map");
  if (!panel || !canvas.clientHeight) return;
  const labels = [
    ...canvas.querySelectorAll<HTMLElement>(".map-pin strong"),
    ...canvas.querySelectorAll<HTMLElement>(".map-label"),
  ];
  for (const label of labels) label.style.translate = "";
  const bounds = canvas.getBoundingClientRect();
  const occupied = Array.from(panel.querySelectorAll(
    ".ops-corridor-filter, .map-controls, .map-key, .map-basemap-badge, .maplibregl-ctrl-attrib, .map-pin, .map-pin span",
  ), (node) => node.getBoundingClientRect());
  const boxes = labels.map((label) => label.getBoundingClientRect());
  labels.forEach((label, i) => {
    const box = boxes[i];
    const selected = label.matches("strong");
    // Prefer the designed position, then try nearby offsets in distance order.
    // Route numbers remain available in the corridor picker if no spot fits.
    const limit = selected ? 120 : 48;
    for (let distance = 0; distance <= limit; distance += 6) {
      for (let dx = -distance; dx <= distance; dx += 6) {
        const dy = distance - Math.abs(dx);
        for (const y of dy ? [-dy, dy] : [0]) {
          const r = new DOMRect(box.left + dx, box.top + y, box.width, box.height);
          if (r.left < bounds.left + 2 || r.top < bounds.top + 2 ||
              r.right > bounds.right - 2 || r.bottom > bounds.bottom - 2) continue;
          if (occupied.some((other) => r.left < other.right + 4 && r.right > other.left - 4 &&
              r.top < other.bottom + 4 && r.bottom > other.top - 4)) continue;
          label.style.translate = `${dx}px ${y}px`;
          label.style.visibility = "";
          occupied.push(r);
          return;
        }
      }
    }
    label.style.visibility = selected ? "" : "hidden";
    if (selected) occupied.push(box);
  });
}
