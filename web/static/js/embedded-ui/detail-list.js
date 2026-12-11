/* Shared read-only detail list. All values are rendered as text, not markup. */
(() => {
    function render(container, entries) {
        const fragment = document.createDocumentFragment();
        for (const [label, value] of entries) {
            const pair = document.createElement('div');
            pair.className = 'ui-detail-pair';
            const term = document.createElement('dt');
            term.className = 'ui-meta';
            term.textContent = label;
            const description = document.createElement('dd');
            description.className = 'ui-name';
            description.textContent = value ?? '';
            pair.append(term, description);
            fragment.append(pair);
        }
        container.replaceChildren(fragment);
    }
    window.GmsDetailList = Object.freeze({render});
})();
