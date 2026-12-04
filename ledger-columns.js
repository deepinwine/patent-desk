(() => {
    const sidebar = document.getElementById('sidebar-content');
    const sidebarToggle = document.getElementById('sidebar-toggle');
    const account = document.body.dataset.account;
    const preferencePrefix = account && account !== 'legacy' ? `patent-desk.${account}` : 'patent-desk';
    const root = document.documentElement;
    const sidebarPreference = root.dataset.ledgerSidebarKey || preferencePrefix;
    const sidebarKey = `${sidebarPreference}.sidebar-collapsed`;
    const collapsedClass = 'ledger-sidebar-collapsed';
    function setSidebar(collapsed) {
        root.classList.toggle(collapsedClass, collapsed);
        sidebarToggle.setAttribute('aria-expanded', String(!collapsed));
        sidebarToggle.setAttribute('aria-label', collapsed ? '展开侧栏' : '收起侧栏');
        sidebarToggle.title = collapsed ? '展开侧栏' : '收起侧栏';
    }
    setSidebar(root.classList.contains(collapsedClass));
    sidebarToggle.addEventListener('click', () => {
        const collapsed = !root.classList.contains(collapsedClass);
        if (collapsed) saveSidebarScroll();
        setSidebar(collapsed);
        if (!collapsed) restoreSidebarScroll();
        try {
            localStorage.setItem(sidebarKey, collapsed ? '1' : '0');
        } catch {
            // The sidebar still works for the current page.
        }
    });

    const sidebarLayout = sidebar.closest('.ledger-layout');
    const sidebarResizer = sidebarLayout.querySelector('.ledger-sidebar-resizer');
    const sidebarWidthKey = `${sidebarPreference}.sidebar-width`;
    function resizeSidebar(width) {
        const max = Math.min(520, Math.floor(sidebarLayout.clientWidth / 2));
        const size = Math.max(220, Math.min(max, Math.round(width)));
        sidebarLayout.style.setProperty('--ledger-sidebar-width', `${size}px`);
        sidebarResizer.setAttribute('aria-valuenow', String(size));
        return size;
    }
    function rememberSidebarWidth(width) {
        try {
            localStorage.setItem(sidebarWidthKey, String(width));
        } catch {
            // The width still works for the current page.
        }
    }
    const sidebarElement = sidebar.closest('.ledger-sidebar');
    const folderNavigation = sidebar.querySelector('.folder-navigation > nav');
    const sidebarScrollKey = `${sidebarPreference}.sidebar-scroll`;
    function saveSidebarScroll() {
        if (root.classList.contains(collapsedClass)) return;
        try {
            localStorage.setItem(sidebarScrollKey, JSON.stringify([sidebarElement.scrollTop, folderNavigation?.scrollTop || 0]));
        } catch {}
    }
    function restoreSidebarScroll() {
        if (root.classList.contains(collapsedClass)) return;
        try {
            const [sidebarTop, foldersTop] = JSON.parse(localStorage.getItem(sidebarScrollKey) || '[0,0]');
            sidebarElement.scrollTop = sidebarTop;
            if (folderNavigation) folderNavigation.scrollTop = foldersTop;
        } catch {}
    }
    restoreSidebarScroll();
    window.addEventListener('pagehide', saveSidebarScroll);
    window.addEventListener('pageshow', event => {
        if (!event.persisted) return;
        try {
            const saved = localStorage.getItem(sidebarKey);
            if (saved !== null) setSidebar(saved === '1');
            const width = Number(localStorage.getItem(sidebarWidthKey));
            if (width > 0) resizeSidebar(width);
        } catch {}
        restoreSidebarScroll();
    });
    function attachPanelResizer(handle, panel, resize, remember) {
        const measuredWidth = () => Math.round(panel.getBoundingClientRect().width);
        const observer = new ResizeObserver(() => handle.setAttribute('aria-valuenow', String(measuredWidth())));
        observer.observe(panel);
        let drag;
        handle.addEventListener('pointerdown', event => {
            if (event.button !== 0) return;
            drag = {id: event.pointerId, x: event.clientX, width: measuredWidth()};
            handle.setPointerCapture(event.pointerId);
            handle.classList.add('is-dragging');
            event.preventDefault();
        });
        handle.addEventListener('pointermove', event => {
            if (drag?.id === event.pointerId) drag.lastWidth = resize(drag.width + event.clientX - drag.x);
        });
        handle.addEventListener('lostpointercapture', event => {
            if (drag?.id !== event.pointerId) return;
            if (drag.lastWidth !== undefined) remember(drag.lastWidth);
            handle.classList.remove('is-dragging');
            drag = undefined;
        });
        handle.addEventListener('keydown', event => {
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            event.preventDefault();
            const offset = event.key === 'ArrowLeft' ? -12 : 12;
            remember(resize(measuredWidth() + offset));
        });
        handle.hidden = false;
        return () => observer.disconnect();
    }
    attachPanelResizer(sidebarResizer, sidebarElement, resizeSidebar, rememberSidebarWidth);

    const folderRows = Array.from(sidebar.querySelectorAll('.folder-entry'));
    const foldersById = new Map(folderRows.map(row => [row.dataset.folder, row]));
    let openFolderMenu;
    for (const menu of sidebar.querySelectorAll('.folder-actions')) {
        menu.addEventListener('toggle', () => {
            if (menu.open) {
                if (openFolderMenu && openFolderMenu !== menu) openFolderMenu.open = false;
                openFolderMenu = menu;
                const scrollArea = menu.closest('.folder-navigation nav');
                const popup = menu.querySelector('.folder-action-menu');
                const area = scrollArea.getBoundingClientRect();
                const menuTop = menu.getBoundingClientRect().top;
                menu.classList.toggle('opens-up', popup.getBoundingClientRect().bottom > area.bottom
                    && menuTop - area.top >= popup.offsetHeight);
            } else if (openFolderMenu === menu) {
                openFolderMenu = undefined;
            }
            if (!menu.open) menu.classList.remove('opens-up');
        });
    }
    document.addEventListener('click', event => {
        if (openFolderMenu && !openFolderMenu.contains(event.target)) openFolderMenu.open = false;
    });
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || !openFolderMenu?.open) return;
        openFolderMenu.open = false;
        openFolderMenu.querySelector('summary').focus();
    });

    let folderNavigationTimer;
    let closeFolderEditor;
    const folderOrderForm = document.getElementById('folder-order-form');
    let folderRequest;
    let countRequest;
    function updateFolderCount(id, count) {
        const link = foldersById.get(id)?.querySelector('.folder-name[data-count]');
        if (!link || link.dataset.count === String(count)) return;
        link.dataset.count = count;
        link.setAttribute('aria-label', `${link.querySelector('.folder-label').textContent}，${count} 件案件`);
        link.querySelector('.folder-count').textContent = `（${count} 件）`;
    }
    async function refreshFolderCounts() {
        if (document.hidden || folderRequest || countRequest) return;
        const controller = new AbortController();
        countRequest = controller;
        try {
            const response = await fetch('/workspace/folder-counts', {cache: 'no-store', signal: controller.signal});
            if (!response.ok || response.redirected) return;
            const counts = await response.json();
            if (controller.signal.aborted) return;
            for (const [id, count] of Object.entries(counts)) updateFolderCount(id, count);
        } catch {
            // Keep the displayed counts if the request fails.
        } finally {
            if (countRequest === controller) countRequest = undefined;
        }
    }
    function setFolderField(form, name, value) {
        if (!form) return;
        let field = form.elements.namedItem(name);
        if (!value) {
            field?.remove();
            return;
        }
        if (!field) {
            field = document.createElement('input');
            field.type = 'hidden';
            field.name = name;
            form.append(field);
        }
        field.value = value;
    }
    async function loadFolder(url, saveHistory = true) {
        folderRequest?.abort();
        countRequest?.abort();
        const controller = new AbortController();
        folderRequest = controller;
        const results = document.querySelector('.ledger-results');
        results.setAttribute('aria-busy', 'true');
        try {
            const response = await fetch(url, {signal: controller.signal, cache: 'no-store'});
            const nextPage = new DOMParser().parseFromString(await response.text(), 'text/html');
            const nextResults = nextPage.querySelector('.ledger-results');
            if (controller.signal.aborted) return;
            if (!response.ok || !nextResults?.querySelector('#ledger-table')) {
                location.assign(url);
                return;
            }
            disposeResults();
            results.replaceWith(nextResults);
            disposeResults = initializeLedgerResults(nextResults);
            for (const next of nextPage.querySelectorAll('.folder-entry .folder-name[data-count]')) {
                updateFolderCount(next.closest('.folder-entry').dataset.folder, next.dataset.count);
            }
            const id = url.searchParams.get('folder') || '';
            sidebar.querySelector('.folder-name[aria-current]')?.removeAttribute('aria-current');
            foldersById.get(id || '0')?.querySelector('.folder-name').setAttribute('aria-current', 'page');
            setFolderField(sidebar.querySelector('.ledger-filters form'), 'folder', id);
            setFolderField(folderOrderForm, 'view_folder', id);
            setFolderField(folderOrderForm, 'view_page', '');
            const heading = document.querySelector('main > h1');
            const nextHeading = nextPage.querySelector('main > h1');
            if (heading && nextHeading) heading.textContent = nextHeading.textContent;
            document.title = nextPage.title;
            if (saveHistory && url.href !== location.href) history.pushState(null, '', url);
        } catch (error) {
            if (!controller.signal.aborted) location.assign(url);
        } finally {
            if (folderRequest === controller) folderRequest = undefined;
            if (!folderRequest) results.removeAttribute('aria-busy');
        }
    }
    function openFolder(link) {
        const target = new URL(link.href);
        const url = new URL(location.href);
        url.pathname = target.pathname;
        const id = target.searchParams.get('folder');
        if (id) url.searchParams.set('folder', id);
        else url.searchParams.delete('folder');
        for (const name of ['page', 'row', 'focus', 'column_notice', 'batch_updated']) url.searchParams.delete(name);
        url.hash = '';
        loadFolder(url);
    }
    if (folderOrderForm) {
        document.addEventListener('visibilitychange', refreshFolderCounts);
        window.addEventListener('focus', refreshFolderCounts);
        window.addEventListener('pageshow', event => {
            if (event.persisted) refreshFolderCounts();
        });
        window.addEventListener('popstate', () => {
            const url = new URL(location.href);
            if (url.pathname === '/workspace' || (url.pathname === '/' && url.searchParams.has('folder'))) {
                loadFolder(url, false);
            }
        });
    }
    if (folderOrderForm?.elements.drag_source) {
        let drag;
        let suppressClickUntil = 0;
        function clearDrop() {
            if (drag.target) drag.target.removeAttribute('data-folder-drop');
            drag.target = undefined;
        }
        function endFolderDrag(event, commit = false) {
            if (!drag || (event.pointerId !== undefined && drag.pointerId !== event.pointerId)) return;
            clearTimeout(drag.timer);
            const {row, target, position, active} = drag;
            clearDrop();
            sidebar.classList.remove('folder-dragging');
            drag = undefined;
            if (!active) return;
            suppressClickUntil = Date.now() + 500;
            if (commit && target) {
                folderOrderForm.elements.drag_source.value = row.dataset.folder;
                folderOrderForm.elements.drag_target.value = target.dataset.folder;
                folderOrderForm.elements.drop_position.value = position;
                folderOrderForm.requestSubmit();
            }
        }
        sidebar.addEventListener('pointerdown', event => {
            if (event.button !== 0 || !event.isPrimary) return;
            const link = event.target.closest('.folder-name[data-count]');
            if (!link) return;
            const row = link.closest('.folder-entry');
            const timer = setTimeout(() => {
                drag.active = true;
                clearTimeout(folderNavigationTimer);
                if (openFolderMenu) openFolderMenu.open = false;
                sidebar.classList.add('folder-dragging');
                link.setPointerCapture(event.pointerId);
            }, 450);
            drag = {row, timer, pointerId: event.pointerId, x: event.clientX, y: event.clientY};
        });
        document.addEventListener('pointermove', event => {
            if (drag?.pointerId !== event.pointerId) return;
            if (!drag.active) {
                if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) > 8) endFolderDrag(event);
                return;
            }
            clearDrop();
            const row = document.elementFromPoint(event.clientX, event.clientY)?.closest('.folder-entry');
            if (!row || row.dataset.folder === '0' || !sidebar.contains(row)) return;
            let ancestor = row;
            while (ancestor && ancestor.dataset.folder !== '0') {
                if (ancestor === drag.row) return;
                ancestor = foldersById.get(ancestor.dataset.parent);
            }
            const bounds = row.getBoundingClientRect();
            const portion = (event.clientY - bounds.top) / bounds.height;
            drag.position = portion < .28 ? 'before' : portion > .72 ? 'after' : 'inside';
            drag.target = row;
            row.dataset.folderDrop = drag.position;
        });
        document.addEventListener('pointerup', event => endFolderDrag(event, true));
        document.addEventListener('pointercancel', event => endFolderDrag(event));
        sidebar.addEventListener('lostpointercapture', event => endFolderDrag(event));
        sidebar.addEventListener('dragstart', event => {
            if (event.target.closest('.folder-name[data-count]')) event.preventDefault();
        });
        sidebar.addEventListener('contextmenu', event => {
            if (drag?.active) event.preventDefault();
        });
        sidebar.addEventListener('click', event => {
            if (Date.now() > suppressClickUntil || !event.target.closest('.folder-name')) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            suppressClickUntil = 0;
        }, true);
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape') endFolderDrag(event);
        });
    }
    for (const row of folderRows) {
        const editor = row.querySelector('.folder-rename-inline');
        const folder = row.querySelector('.folder-name');
        folder.addEventListener('click', event => {
            if (event.button !== 0 || event.ctrlKey || event.shiftKey || event.metaKey || event.altKey) return;
            event.preventDefault();
            clearTimeout(folderNavigationTimer);
            if (!editor || event.detail === 0 || (event.pointerType && event.pointerType !== 'mouse')) {
                openFolder(folder);
            } else if (event.detail === 1) {
                // Wait briefly for the second click before opening the folder.
                folderNavigationTimer = setTimeout(() => openFolder(folder), 450);
            }
        });
        if (!editor) continue;
        const name = editor.elements.folder_name;
        const cancel = editor.querySelector('button[type="button"]');

        function closeEditor() {
            editor.hidden = true;
            editor.reset();
            folder.setAttribute('aria-expanded', 'false');
            closeFolderEditor = undefined;
        }

        function openEditor() {
            clearTimeout(folderNavigationTimer);
            if (closeFolderEditor && closeFolderEditor !== closeEditor) closeFolderEditor();
            closeFolderEditor = closeEditor;
            editor.hidden = false;
            folder.setAttribute('aria-expanded', 'true');
            name.focus();
            name.select();
        }

        row.querySelector('.folder-menu-edit').addEventListener('click', event => {
            event.preventDefault();
            row.querySelector('.folder-actions').open = false;
            openEditor();
        });
        folder.addEventListener('dblclick', event => {
            if (event.ctrlKey || event.shiftKey || event.metaKey || event.altKey) return;
            event.preventDefault();
            openEditor();
        });
        folder.addEventListener('keydown', event => {
            if (event.key !== 'F2' || event.isComposing) return;
            event.preventDefault();
            openEditor();
        });
        cancel.addEventListener('click', () => {
            closeEditor();
            folder.focus();
        });
        editor.addEventListener('keydown', event => {
            if (event.key === 'Escape' && !event.isComposing) {
                event.preventDefault();
                closeEditor();
                folder.focus();
            }
        });
    }

    function initializeFilterSearch(scope) {
        for (const search of scope.querySelectorAll('[data-filter-search]')) {
            const picker = search.closest('.searchable-filter');
            const options = picker.querySelectorAll('fieldset label');
            const empty = picker.querySelector('[data-filter-search-empty]');
            search.hidden = false;
            const update = () => {
                const query = search.value.trim().normalize('NFKC').toLocaleLowerCase();
                let matched = false;
                for (const option of options) {
                    const name = (option.querySelector('.facet-value') || option).textContent.normalize('NFKC').toLocaleLowerCase();
                    const matches = name.includes(query);
                    matched ||= matches;
                    option.hidden = !matches;
                }
                empty.hidden = matched;
            };
            search.addEventListener('input', update);
            search.addEventListener('keydown', event => {
                if (event.key === 'Enter') event.preventDefault();
            });
            update();
        }
    }

    function initializeDateFilters(scope) {
        for (const filter of scope.querySelectorAll('.blankable-filter')) {
            const blank = filter.querySelector('.column-blank-option input');
            const inputs = filter.querySelectorAll('input:not([type="checkbox"]), select');
            function updateBlank() {
                for (const input of inputs) input.disabled = blank.checked;
            }
            blank.addEventListener('change', updateBlank);
            updateBlank();
            const dates = filter.querySelectorAll('input[type="date"]');
            if (dates.length === 2) {
                const [start, end] = dates;
                const shortcut = filter.querySelector('[data-date-year]');
                const yearFilters = filter.querySelectorAll('input[type="checkbox"][name="year"]');
                function clearYearFilter() {
                    for (const year of yearFilters) year.checked = false;
                }
                function updateRange() {
                    end.min = start.value;
                    start.max = end.value;
                    if (shortcut) {
                        const year = start.value.slice(0, 4);
                        shortcut.value = start.value === `${year}-01-01` && end.value === `${year}-12-31` ? year : '';
                        if (shortcut.selectedIndex === -1) shortcut.value = '';
                    }
                }
                for (const date of dates) date.addEventListener('input', () => {
                    clearYearFilter();
                    updateRange();
                });
                blank.addEventListener('change', () => {
                    if (blank.checked) clearYearFilter();
                });
                shortcut?.addEventListener('change', () => {
                    if (!shortcut.value) return;
                    start.value = `${shortcut.value}-01-01`;
                    end.value = `${shortcut.value}-12-31`;
                    updateRange();
                });
                for (const year of yearFilters) {
                    year.addEventListener('change', () => {
                        if (!year.checked) return;
                        start.value = '';
                        end.value = '';
                        blank.checked = false;
                        updateBlank();
                        updateRange();
                    });
                }
                updateRange();
            }
        }
    }

    function initializeLedgerResults(results) {
        const table = results.querySelector('#ledger-table');
        initializeDateFilters(results);
        initializeFilterSearch(results);
        const facetToggle = results.querySelector('#ledger-facet-toggle');
        const facetKey = sidebarPreference + '.facets-collapsed';
        const facetWidthKey = sidebarPreference + '.facets-width';
        const disposeFacetResizer = attachPanelResizer(
            results.querySelector('.ledger-facet-resizer'), results.querySelector('.ledger-facets'),
            width => {
                const max = Math.min(500, Math.floor(results.clientWidth * .48));
                const size = Math.min(max, Math.max(190, Math.round(width)));
                root.style.setProperty('--saved-ledger-facets-width', `${size}px`);
                return size;
            },
            width => {
                try { localStorage.setItem(facetWidthKey, String(width)); } catch {}
            },
        );
        function reflectFacets(collapsed) {
            root.classList.toggle('ledger-facets-collapsed', collapsed);
            facetToggle.setAttribute('aria-expanded', String(!collapsed));
            facetToggle.setAttribute('aria-label', collapsed ? '展开栏目统计' : '收起栏目统计');
            facetToggle.textContent = collapsed ? '统计' : '收起';
        }
        reflectFacets(root.classList.contains('ledger-facets-collapsed'));
        facetToggle.hidden = false;
        facetToggle.addEventListener('click', () => {
            const collapsed = !root.classList.contains('ledger-facets-collapsed');
            reflectFacets(collapsed);
            try { localStorage.setItem(facetKey, collapsed ? '1' : '0'); } catch {}
        });
        for (const facet of results.querySelectorAll('.ledger-facet')) {
            const key = sidebarPreference + '.facet.' + facet.dataset.facet;
            try { facet.open = localStorage.getItem(key) === '1'; } catch {}
            facet.addEventListener('toggle', () => {
                try { localStorage.setItem(key, facet.open ? '1' : '0'); } catch {}
            });
        }

        if (!table) return disposeFacetResizer;
        const header = table.rows[0];
        const tools = results.querySelector('.column-tools');
        const announcement = tools.querySelector('[role="status"]');
        const storageKey = `${preferencePrefix}.ledger-column-order`;
        const movableHeaders = () => Array.from(header.cells).filter(cell => cell.hasAttribute('data-column'));
        const currentOrder = () => movableHeaders().map(cell => cell.dataset.column);
        const defaultOrder = currentOrder();

        for (const button of header.querySelectorAll('.column-filter')) {
            const dialog = document.getElementById(button.getAttribute('aria-controls'));
            if (!dialog || typeof dialog.showModal !== 'function') continue;
            button.addEventListener('click', () => dialog.showModal());
            dialog.querySelector('[data-close-filter]').addEventListener('click', () => dialog.close());
            button.hidden = false;
        }

        function applyOrder(order) {
            const positionsByKey = new Map(movableHeaders().map(cell => [cell.dataset.column, cell.cellIndex]));
            const positions = order.map(key => positionsByKey.get(key));
            for (const row of table.rows) {
                const cells = Array.from(row.cells);
                for (const position of positions) row.append(cells[position]);
            }
        }

        function moveColumn(from, to, handle) {
            if (from === to) return;
            const order = currentOrder();
            order.splice(to, 0, order.splice(from, 1)[0]);
            applyOrder(order);
            try {
                localStorage.setItem(storageKey, JSON.stringify(order));
            } catch {
                // Reordering still works for the current page if storage is blocked.
            }
            handle.focus({ preventScroll: true });
            handle.scrollIntoView({ block: 'nearest', inline: 'nearest' });
            announcement.textContent = `${handle.getAttribute('aria-label')}至第 ${to + 1} 列`;
        }

        try {
            const saved = JSON.parse(localStorage.getItem(storageKey));
            if (Array.isArray(saved)) {
                const order = new Set(saved.filter(key => defaultOrder.includes(key)));
                defaultOrder.forEach(key => order.add(key));
                applyOrder(Array.from(order));
            }
        } catch {
            // Keep the default order when a saved preference cannot be read.
        }

        document.getElementById('reset-ledger-columns').addEventListener('click', () => {
            applyOrder(defaultOrder);
            try {
                localStorage.removeItem(storageKey);
            } catch {
                // The default order is already restored on the page.
            }
            announcement.textContent = '已恢复默认列顺序';
        });

        for (const handle of header.querySelectorAll('.column-handle')) {
            const source = handle.closest('th');
            let pointerId;
            let target;

            function clearTarget() {
                target?.classList.remove('column-drop-before', 'column-drop-after');
                target = undefined;
            }

            handle.addEventListener('pointerdown', event => {
                if (event.button !== 0 || !event.isPrimary) return;
                pointerId = event.pointerId;
                handle.setPointerCapture(pointerId);
                source.classList.add('column-moving');
            });
            handle.addEventListener('pointermove', event => {
                if (event.pointerId !== pointerId) return;
                clearTarget();
                const cell = document.elementFromPoint(event.clientX, event.clientY)?.closest('th');
                if (!cell?.dataset.column || cell.parentElement !== header || cell === source) return;
                target = cell;
                target.classList.add(source.cellIndex < target.cellIndex ? 'column-drop-after' : 'column-drop-before');
            });
            function endDrag(event) {
                if (event.pointerId !== pointerId) return;
                const destination = document.elementFromPoint(event.clientX, event.clientY)?.closest('th');
                clearTarget();
                pointerId = undefined;
                source.classList.remove('column-moving');
                if (event.type === 'pointerup' && destination?.dataset.column && destination.parentElement === header) {
                    const columns = movableHeaders();
                    moveColumn(columns.indexOf(source), columns.indexOf(destination), handle);
                }
            }
            handle.addEventListener('pointerup', endDrag);
            handle.addEventListener('pointercancel', endDrag);
            handle.addEventListener('lostpointercapture', endDrag);
            handle.addEventListener('keydown', event => {
                if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
                event.preventDefault();
                const columns = movableHeaders();
                const from = columns.indexOf(source);
                const to = from + (event.key === 'ArrowLeft' ? -1 : 1);
                if (to >= 0 && to < columns.length) moveColumn(from, to, handle);
            });
            handle.hidden = false;
        }
        tools.hidden = false;

        const widthStorageKey = `${preferencePrefix}.ledger-column-widths`;
        const minWidth = 64;
        const maxWidth = 1800;
        const resizers = Array.from(header.querySelectorAll('.column-resizer'));
        const resetWidths = document.getElementById('reset-ledger-widths');
        const overrides = new Map();
        let baseWidths;

        function visibleHeaders() {
            return Array.from(header.cells).filter(cell => !cell.hidden);
        }

        function applyWidths() {
            const visible = visibleHeaders();
            if (overrides.size && !baseWidths) {
                baseWidths = new Map(visible.map(cell => [cell, cell.getBoundingClientRect().width]));
            }
            table.classList.toggle('column-widths-set', Boolean(overrides.size));
            if (overrides.size) {
                let total = 0;
                for (const cell of visible) {
                    const width = overrides.get(cell.dataset.column) ?? baseWidths.get(cell);
                    cell.style.width = `${width}px`;
                    total += width;
                }
                table.style.width = `${total}px`;
            } else {
                for (const cell of visible) cell.style.removeProperty('width');
                table.style.removeProperty('width');
                baseWidths = undefined;
            }
        }

        function setColumnWidth(cell, width) {
            const value = Math.max(minWidth, Math.min(maxWidth, Math.round(width)));
            overrides.set(cell.dataset.column, value);
            applyWidths();
            return value;
        }

        function saveWidths() {
            try {
                if (overrides.size) localStorage.setItem(widthStorageKey, JSON.stringify(Object.fromEntries(overrides)));
                else localStorage.removeItem(widthStorageKey);
            } catch {
                // The widths still apply to the current page.
            }
        }

        try {
            const saved = JSON.parse(localStorage.getItem(widthStorageKey));
            for (const cell of movableHeaders()) {
                const value = saved?.[cell.dataset.column];
                if (Number.isFinite(value) && value >= minWidth && value <= maxWidth) overrides.set(cell.dataset.column, value);
            }
        } catch {
            // Keep automatic sizing when the stored widths cannot be read.
        }
        if (overrides.size) applyWidths();
        const widthDialog = document.getElementById('ledger-width-dialog');
        const widthButton = document.getElementById('set-ledger-width');
        if (widthDialog && widthButton && typeof widthDialog.showModal === 'function') {
            const form = widthDialog.querySelector('form');
            const column = form.elements.width_column;
            const input = form.elements.column_width;
            input.min = String(minWidth);
            input.max = String(maxWidth);
            input.step = '1';
            const targetColumn = () => movableHeaders().find(cell => !cell.hidden && cell.dataset.column === column.value);
            function showCurrentWidth() {
                const cell = targetColumn();
                if (cell) input.value = String(Math.max(minWidth, Math.min(maxWidth, Math.round(cell.getBoundingClientRect().width))));
            }
            widthButton.disabled = column.options.length === 0;
            widthButton.addEventListener('click', () => {
                showCurrentWidth();
                widthDialog.showModal();
                input.focus();
                input.select();
            });
            column.addEventListener('change', showCurrentWidth);
            widthDialog.querySelector('[data-close-width]').addEventListener('click', () => widthDialog.close());
            form.addEventListener('submit', event => {
                event.preventDefault();
                const cell = targetColumn();
                if (!cell || !input.reportValidity()) return;
                const width = setColumnWidth(cell, input.valueAsNumber);
                saveWidths();
                cell.querySelector('.column-resizer')?.setAttribute('aria-valuenow', String(width));
                announcement.textContent = `已设置列宽为 ${width} 像素`;
                widthDialog.close();
            });
        }
        resetWidths.hidden = false;
        resetWidths.addEventListener('click', () => {
            overrides.clear();
            applyWidths();
            saveWidths();
            for (const resizer of resizers) {
                const cell = resizer.closest('th');
                if (!cell.hidden) resizer.setAttribute('aria-valuenow', String(Math.round(cell.getBoundingClientRect().width)));
            }
            announcement.textContent = '已恢复默认列宽';
        });

        for (const resizer of resizers) {
            const cell = resizer.closest('th');
            const key = cell.dataset.column;
            let drag;

            function reportWidth() {
                resizer.setAttribute('aria-valuenow', String(Math.round(cell.getBoundingClientRect().width)));
            }

            resizer.setAttribute('aria-valuemin', String(minWidth));
            resizer.setAttribute('aria-valuemax', String(maxWidth));
            resizer.addEventListener('focus', reportWidth);
            resizer.addEventListener('pointerdown', event => {
                if (event.button !== 0 || !event.isPrimary) return;
                drag = {id: event.pointerId, x: event.clientX, width: cell.getBoundingClientRect().width, previous: overrides.get(key)};
                resizer.setPointerCapture(event.pointerId);
                cell.classList.add('column-resizing');
                event.preventDefault();
            });
            resizer.addEventListener('pointermove', event => {
                if (event.pointerId !== drag?.id || (event.clientX === drag.x && !drag.changed)) return;
                drag.changed = true;
                setColumnWidth(cell, drag.width + event.clientX - drag.x);
            });
            function finishResize(event) {
                if (event.pointerId !== drag?.id) return;
                if (drag.changed && event.type !== 'pointerup') {
                    if (drag.previous === undefined) overrides.delete(key);
                    else overrides.set(key, drag.previous);
                    applyWidths();
                } else if (drag.changed) {
                    saveWidths();
                }
                cell.classList.remove('column-resizing');
                drag = undefined;
                reportWidth();
            }
            resizer.addEventListener('pointerup', finishResize);
            resizer.addEventListener('pointercancel', finishResize);
            resizer.addEventListener('lostpointercapture', finishResize);
            resizer.addEventListener('keydown', event => {
                if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
                event.preventDefault();
                setColumnWidth(cell, cell.getBoundingClientRect().width + (event.key === 'ArrowLeft' ? -12 : 12));
                saveWidths();
                reportWidth();
            });
            resizer.hidden = false;
            if (!cell.hidden) reportWidth();
        }

        table.addEventListener('dblclick', event => {
            if (event.target.closest('a, button, input, select')) return;
            const cell = event.target.closest('.ledger-editable > td');
            if (!cell) return;
            const column = header.cells[cell.cellIndex].dataset.column;
            if (!column) return;
            const link = cell.parentElement.querySelector('.ledger-edit-link');
            const url = new URL(link.href);
            url.searchParams.set('focus', column);
            url.hash = '';
            window.location.assign(url.href);
        });
        table.querySelector('[data-edit-focus] input, [data-edit-focus] select')?.focus();

        const pickColumn = header.querySelector('.ledger-pick');
        const pickObserver = new ResizeObserver(() => {
            table.style.setProperty('--pick-width', `${pickColumn.getBoundingClientRect().width}px`);
        });
        pickObserver.observe(pickColumn);
        const lifetime = new AbortController();
        const toolbarMenus = results.querySelectorAll('.ledger-toolbar-popup');
        document.addEventListener('click', event => {
            for (const menu of toolbarMenus) {
                if (menu.open && !menu.contains(event.target)) menu.open = false;
            }
        }, {signal: lifetime.signal});
        results.addEventListener('keydown', event => {
            if (event.key !== 'Escape') return;
            const menu = event.target.closest('.ledger-toolbar-popup[open]');
            if (!menu) return;
            menu.open = false;
            menu.querySelector('summary').focus();
        }, {signal: lifetime.signal});

        const selectAll = document.getElementById('select-all-cases');
        if (selectAll) {
            const checks = Array.from(table.querySelectorAll('.case-checkbox')).filter(check => !check.disabled);
            const counter = document.getElementById('selected-case-count');
            const toolbar = counter.closest('.ledger-selection-toolbar');
            const exportMenu = toolbar.querySelector('.ledger-export-popup');
            const actions = Array.from(document.getElementById('case-selection').elements).filter(element => element.tagName === 'BUTTON');
            function updateSelection() {
                const selected = checks.filter(check => check.checked).length;
                selectAll.checked = selected === checks.length;
                selectAll.indeterminate = selected > 0 && selected < checks.length;
                for (const action of actions) action.disabled = selected === 0;
                counter.textContent = `已选 ${selected} 件`;
                toolbar.hidden = selected === 0;
                if (!selected) exportMenu.open = false;
            }
            selectAll.addEventListener('change', () => {
                for (const check of checks) check.checked = selectAll.checked;
                updateSelection();
            });
            for (const check of checks) check.addEventListener('change', updateSelection);
            window.addEventListener('pageshow', updateSelection, {signal: lifetime.signal});
            selectAll.hidden = false;
            counter.hidden = false;
            updateSelection();
        }
        return () => {
            pickObserver.disconnect();
            disposeFacetResizer();
            lifetime.abort();
        };
    }

    initializeDateFilters(sidebar);
    initializeFilterSearch(sidebar);
    let disposeResults = initializeLedgerResults(document.querySelector('.ledger-results'));
    document.documentElement.classList.remove('ledger-restoring-columns');
})();
