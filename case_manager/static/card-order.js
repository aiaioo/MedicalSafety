// Dropping one card on another, to put the cards of a bucket in the user's order.
window.cardDropTarget = function (card, isDragging, onDrop) {
  // Side by side, the pointer's left or right half says before or after; in a single column, its top or bottom half.
  const isAfter = (e) => {
    const box = card.getBoundingClientRect();
    return box.width > card.parentElement.clientWidth * 0.6
      ? e.clientY > box.top + box.height / 2
      : e.clientX > box.left + box.width / 2;
  };
  const clear = () => card.classList.remove("drop-before", "drop-after");
  card.addEventListener("dragover", (e) => {
    if (!isDragging()) return; // the bucket deals with it
    e.preventDefault();
    e.stopPropagation();
    const after = isAfter(e);
    card.classList.toggle("drop-after", after);
    card.classList.toggle("drop-before", !after);
  });
  card.addEventListener("dragleave", (e) => { if (!card.contains(e.relatedTarget)) clear(); });
  card.addEventListener("dragend", clear);
  card.addEventListener("drop", (e) => {
    if (!isDragging()) return;
    e.preventDefault();
    e.stopPropagation();
    clear();
    onDrop(isAfter(e), e);
  });
};

// `ids` with `id` moved (or added) just before or after `targetId`.
window.placeBeside = function (ids, id, targetId, after) {
  const rest = ids.filter((x) => x !== id);
  rest.splice(rest.indexOf(targetId) + (after ? 1 : 0), 0, id);
  return rest;
};
