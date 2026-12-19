// Section shortcuts follow the panels that each integration actually exposes.
function mountShortcuts(panels) {
    const nav = document.createElement('nav');
    nav.className = 'app-links';
    nav.setAttribute('aria-label', 'On this page');
    panels[0].before(nav);
    const links = panels.map((panel) => {
        const link = document.createElement('a');
        link.href = '#' + panel.id;
        link.append(panel.querySelector('.app-box__icon i').cloneNode(),
            panel.querySelector('.app-box__title').textContent);
        nav.append(link);
        return link;
    });

    const update = () => {
        let visible = 0;
        panels.forEach((panel, i) => {
            links[i].hidden = panel.hidden;
            if (!panel.hidden) visible++;
            if (location.hash === links[i].hash) links[i].setAttribute('aria-current', 'location');
            else links[i].removeAttribute('aria-current');
        });
        nav.hidden = visible < 2;
    };
    const observer = new MutationObserver(update);
    for (const panel of panels) observer.observe(panel, { attributeFilter: ['hidden'] });
    window.addEventListener('hashchange', update);
    update();
}

// Keep horizontal scrolling available to mouse, keyboard and touch users.
function mountShelf(shelf) {
    const heading = shelf.parentElement.querySelector('.app-box__subtitle');
    const controls = document.createElement('span');
    controls.className = 'shelf-controls';
    const buttons = [-1, 1].map((direction) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'icon-btn';
        button.setAttribute('aria-label', direction < 0 ? 'Previous items' : 'Next items');
        button.setAttribute('aria-controls', shelf.id);
        const icon = document.createElement('i');
        icon.className = 'fa-solid fa-chevron-' + (direction < 0 ? 'left' : 'right');
        button.append(icon);
        button.onclick = () => shelf.scrollBy({
            left: direction * shelf.clientWidth * 0.85,
            behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
        });
        controls.append(button);
        return button;
    });
    heading.append(controls);
    const update = () => {
        const end = shelf.scrollWidth - shelf.clientWidth;
        controls.hidden = end <= 1;
        buttons[0].disabled = shelf.scrollLeft < 1;
        buttons[1].disabled = shelf.scrollLeft >= end - 1;
    };
    shelf.addEventListener('scroll', update, { passive: true });
    new ResizeObserver(update).observe(shelf);
    new MutationObserver(update).observe(shelf, { childList: true });
    update();
}

function mountSettingsSearch(nav) {
    nav.insertAdjacentHTML('afterbegin', `
        <label class="settings-search">
            <i class="fa-solid fa-magnifying-glass"></i>
            <input type="search" autocomplete="off" aria-label="Find a settings section" placeholder="Find a section">
        </label>`);
    nav.insertAdjacentHTML('beforeend', '<span id="settings-no-match" role="status" hidden>No matching sections</span>');
    const input = nav.querySelector('input');
    const links = [...nav.querySelectorAll('a[href^="#"]')];
    const groups = [...nav.querySelectorAll('.settings-nav__group')];
    const normalize = (text) => text.toLowerCase().replace(/[\s-]+/g, '');
    // Only index static headings and labels. Never read saved form values.
    const names = links.map((link) => {
        const section = document.getElementById(link.hash.slice(1))?.closest('.set');
        const fields = section ? [...section.querySelectorAll('.set__title, legend, label[for]')] : [];
        return normalize([link, ...fields].map((item) => item.textContent).join(' '));
    });
    function filter() {
        const query = normalize(input.value);
        links.forEach((link, i) => { link.hidden = !names[i].includes(query); });
        for (const group of groups) {
            let item = group.nextElementSibling;
            while (item?.matches('a[hidden]')) item = item.nextElementSibling;
            group.hidden = !item?.matches('a');
        }
        document.getElementById('settings-no-match').hidden = links.some((link) => !link.hidden);
        nav.scrollTop = nav.scrollLeft = 0;
    }
    // Follow the page's current-section marker without scrolling the forms.
    const revealCurrent = () => {
        const active = nav.querySelector('.is-current');
        if (!active || input.value || nav.contains(document.activeElement)) return;
        const box = active.getBoundingClientRect();
        const bounds = nav.getBoundingClientRect();
        if (matchMedia('(max-width: 900px)').matches) {
            if (box.left < bounds.left || box.right > bounds.right) nav.scrollLeft += box.left - bounds.left - 10;
        } else {
            const top = input.parentElement.getBoundingClientRect().bottom + 8;
            if (box.top < top) nav.scrollTop += box.top - top;
            else if (box.bottom > bounds.bottom) nav.scrollTop += box.bottom - bounds.bottom + 10;
        }
    };
    new MutationObserver(revealCurrent).observe(nav, { subtree: true, attributeFilter: ['class'] });
    input.addEventListener('input', filter);
    input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
            event.preventDefault();
            links.find((link) => !link.hidden)?.click();
        }
    });
    nav.addEventListener('click', (event) => {
        const link = event.target.closest('a');
        if (!link) return;
        if (input.value) {
            input.value = '';
            filter();
        }
        const heading = document.getElementById(link.hash.slice(1));
        if (heading) {
            heading.tabIndex = -1;
            heading.focus({ preventScroll: true });
        }
    });
}

const panels = [...document.querySelectorAll('.workspace > .app-box')];
if (panels.length) mountShortcuts(panels);
document.querySelectorAll('.workspace :is(.albums, .posters)').forEach(mountShelf);
const index = document.getElementById('settings-nav');
if (index) mountSettingsSearch(index);
