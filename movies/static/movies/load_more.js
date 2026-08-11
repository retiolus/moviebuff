document.addEventListener('DOMContentLoaded', () => {
  const loadMoreBtn = document.getElementById('load-more');
  const grid = document.getElementById('movie-grid');
  if (!loadMoreBtn || !grid) return;

  const perPage = parseInt(loadMoreBtn.dataset.perPage || '0', 10);
  // What is waiting for should look like what is coming: a wall of posters grows by
  // posters, a list of results by lines of one.
  const asRows = grid.dataset.placeholder === 'row';

  const makePlaceholder = () => {
    const item = document.createElement(asRows ? 'li' : 'div');
    item.className = asRows ? 'd-flex gap-3 py-3 border-bottom' : 'col';
    item.setAttribute('aria-hidden', 'true');
    item.innerHTML = asRows
      ? `<span class="search-result-poster flex-shrink-0 placeholder"></span>
         <div class="flex-grow-1 placeholder-glow">
           <span class="placeholder col-6 d-block mb-2"></span>
           <span class="placeholder col-4 d-block"></span>
         </div>`
      : `<div class="card h-100 shadow-sm overflow-hidden placeholder-glow">
           <div class="ratio ratio-2x3"><span class="placeholder"></span></div>
         </div>`;
    return item;
  };

  loadMoreBtn.addEventListener('click', () => {
    const nextUrl = loadMoreBtn.dataset.nextUrl;
    if (!nextUrl) return;

    const placeholders = [];
    for (let i = 0; i < perPage; i++) {
      const item = makePlaceholder();
      grid.appendChild(item);
      placeholders.push(item);
    }

    fetch(nextUrl, { headers: { 'X-Requested-With': 'XMLHttpRequest' } })
      .then(response => response.json())
      .then(data => {
        placeholders.forEach(ph => ph.remove());
        grid.insertAdjacentHTML('beforeend', data.html);
        if (data.next_url) {
          loadMoreBtn.dataset.nextUrl = data.next_url;
        } else {
          loadMoreBtn.remove();
        }
      });
  });
});
