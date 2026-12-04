/*
 * Shared motion and feedback for every page.
 *
 *  - [data-reveal]            children stagger in when scrolled into view
 *  - any form submit           the submit button shows a spinner, double submits are blocked
 *  - form[data-undo]           removes the item right away and shows an Undo toast;
 *                              the real POST is sent when the toast runs out
 *  - [data-rules-for]          password rules tick off as the user types
 *  - [data-odometer]           numbers roll from their last seen value
 *  - [data-rotate]             a pill that names each of its words in turn
 *  - [data-word-reveal]        a paragraph whose words light up as it scrolls up the screen
 *  - [data-stage]              the home services stage: one in focus, the rest at the sides
 *
 * Everything respects prefers-reduced-motion.
 */
(function () {
    'use strict';

    var reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    document.documentElement.classList.add('js');

    /* ---------- Stagger in on scroll ---------- */
    function setupReveal() {
        var groups = document.querySelectorAll('[data-reveal]');

        groups.forEach(function (group) {
            Array.prototype.forEach.call(group.children, function (child, index) {
                // After the 6th item, the rest come in together.
                child.style.setProperty('--i', Math.min(index, 6));
            });
        });

        if (reduceMotion || !('IntersectionObserver' in window)) {
            groups.forEach(function (group) { group.classList.add('is-in'); });
            return;
        }

        var observer = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) {
                if (entry.isIntersecting) {
                    entry.target.classList.add('is-in');
                    observer.unobserve(entry.target);
                }
            });
        }, { threshold: 0.1, rootMargin: '0px 0px -40px 0px' });

        groups.forEach(function (group) { observer.observe(group); });
    }

    /* ---------- Busy submit buttons ---------- */
    function setupBusyButtons() {
        document.addEventListener('submit', function (event) {
            var form = event.target;
            if (event.defaultPrevented || form.hasAttribute('data-no-busy')) return;

            var button = event.submitter || form.querySelector('[type="submit"]');
            if (!button) return;

            if (button.classList.contains('is-busy')) {
                event.preventDefault();
                return;
            }

            button.classList.add('is-busy');
            button.setAttribute('aria-busy', 'true');
            // Disable after the browser has read the form, so the submit still goes through.
            setTimeout(function () { button.disabled = true; }, 0);
        });

        // Coming back with the Back button restores the page from cache: clear spinners.
        window.addEventListener('pageshow', function (event) {
            if (!event.persisted) return;
            document.querySelectorAll('button.is-busy').forEach(function (button) {
                button.classList.remove('is-busy');
                button.removeAttribute('aria-busy');
                button.disabled = false;
            });
        });
    }

    /* ---------- Toasts ---------- */
    var toastRegion = null;

    function getToastRegion() {
        if (!toastRegion) {
            toastRegion = document.createElement('div');
            toastRegion.className = 'toast-region';
            toastRegion.setAttribute('aria-live', 'polite');
            document.body.appendChild(toastRegion);
        }
        return toastRegion;
    }

    function dismissToast(toast) {
        if (toast.classList.contains('is-leaving')) return;
        toast.classList.add('is-leaving');
        setTimeout(function () { toast.remove(); }, reduceMotion ? 0 : 120);
    }

    // Shows a toast with one action. Returns a function that closes it.
    function showToast(message, actionLabel, onAction, duration, onExpire) {
        var region = getToastRegion();
        var toast = document.createElement('div');
        toast.className = 'toast';

        var text = document.createElement('p');
        text.textContent = message;
        toast.appendChild(text);

        var timer = null;
        var remaining = duration;
        var startedAt = 0;

        function start() {
            startedAt = Date.now();
            timer = setTimeout(function () {
                dismissToast(toast);
                if (onExpire) onExpire();
            }, remaining);
        }

        function pause() {
            clearTimeout(timer);
            remaining -= Date.now() - startedAt;
        }

        if (actionLabel) {
            var action = document.createElement('button');
            action.type = 'button';
            action.textContent = actionLabel;
            action.addEventListener('click', function () {
                clearTimeout(timer);
                dismissToast(toast);
                onAction();
            });
            toast.appendChild(action);
        }

        // Hovering or focusing the toast pauses its timer.
        toast.addEventListener('mouseenter', pause);
        toast.addEventListener('mouseleave', start);
        toast.addEventListener('focusin', pause);
        toast.addEventListener('focusout', start);

        // At most 3 on screen: the oldest finishes early (and sends its delete).
        var existing = region.querySelectorAll('.toast:not(.is-leaving)');
        if (existing.length >= 3) existing[0].dispatchEvent(new Event('expire'));

        toast.addEventListener('expire', function () {
            clearTimeout(timer);
            dismissToast(toast);
            if (onExpire) onExpire();
        });

        region.appendChild(toast);
        start();
    }

    /* ---------- Delete with Undo ---------- */
    function setupUndoForms() {
        var pending = [];

        document.querySelectorAll('form[data-undo]').forEach(function (form) {
            form.addEventListener('submit', function (event) {
                event.preventDefault();

                var target = form.closest(form.dataset.undoTarget) || form;
                var job = { form: form, done: false };
                pending.push(job);

                target.classList.add('is-removing');
                setTimeout(function () {
                    if (!job.done) target.hidden = true;
                }, reduceMotion ? 0 : 180);

                function restore() {
                    target.hidden = false;
                    target.classList.remove('is-removing');
                    target.classList.add('is-restored');
                    setTimeout(function () { target.classList.remove('is-restored'); }, 300);
                }

                // Sent in the background so several deletes in a row all go through.
                // Once none are left waiting, reload so totals and counts are fresh.
                function send() {
                    if (job.done) return;
                    job.done = true;
                    job.sending = true;
                    fetch(form.action, {
                        method: 'POST',
                        body: new FormData(form),
                        credentials: 'same-origin'
                    }).then(function (response) {
                        if (!response.ok) throw new Error(response.status);
                        job.sending = false;
                        var busy = pending.some(function (other) { return !other.done || other.sending; });
                        if (!busy) window.location.reload();
                    }).catch(function () {
                        job.sending = false;
                        restore();
                        showToast('That could not be deleted. Please try again.', null, null, 5000);
                    });
                }

                showToast(form.dataset.undo, 'Undo', function () {
                    job.done = true;
                    restore();
                }, 6000, send);
            });
        });

        // If the page is left before a toast runs out, still send the delete.
        window.addEventListener('pagehide', function () {
            pending.forEach(function (job) {
                if (job.done) return;
                job.done = true;
                navigator.sendBeacon(job.form.action, new FormData(job.form));
            });
        });
    }

    /* ---------- Password rules ---------- */
    function setupRules() {
        document.querySelectorAll('[data-rules-for]').forEach(function (list) {
            var field = document.getElementById(list.dataset.rulesFor);
            if (!field) return;

            var rules = Array.prototype.slice.call(list.querySelectorAll('[data-rule]'));
            var touched = {};

            function fieldsFor(rule) {
                var parts = rule.dataset.rule.split(':');
                var fields = [field];
                if (parts[0] === 'match') fields.push(document.getElementById(parts[1]));
                return fields.filter(Boolean);
            }

            function check() {
                rules.forEach(function (rule) {
                    var parts = rule.dataset.rule.split(':');
                    var met = false;

                    if (parts[0] === 'length') {
                        met = field.value.length >= Number(parts[1]);
                    } else if (parts[0] === 'match') {
                        var other = document.getElementById(parts[1]);
                        met = field.value.length > 0 && other && field.value === other.value;
                    }

                    // Red only once every field the rule depends on has been left once.
                    var allTouched = fieldsFor(rule).every(function (input) { return touched[input.id]; });
                    rule.classList.toggle('met', met);
                    rule.classList.toggle('unmet', allTouched && !met);
                });
            }

            var watched = [];
            rules.forEach(function (rule) {
                fieldsFor(rule).forEach(function (input) {
                    if (watched.indexOf(input) !== -1) return;
                    watched.push(input);
                    input.addEventListener('input', check);
                    input.addEventListener('blur', function () {
                        if (input.value) touched[input.id] = true;
                        check();
                    });
                });
            });
        });
    }

    /* ---------- Odometer numbers ---------- */
    function toNumber(text) {
        return parseFloat(text.replace(/[^0-9.\-]/g, '')) || 0;
    }

    function roll(element, from, to) {
        var up = toNumber(to) >= toNumber(from);
        var length = Math.max(from.length, to.length);
        from = from.padStart(length, ' ');
        to = to.padStart(length, ' ');

        element.setAttribute('aria-label', to.trim());
        element.textContent = '';

        var changed = 0;
        var animations = [];

        for (var i = length - 1; i >= 0; i--) {
            var oldChar = from[i];
            var newChar = to[i];
            var span = document.createElement('span');
            span.setAttribute('aria-hidden', 'true');

            if (oldChar === newChar || !/\d/.test(newChar)) {
                span.textContent = newChar === ' ' ? '' : newChar;
                element.insertBefore(span, element.firstChild);
                continue;
            }

            span.className = 'odo-col';
            var strip = document.createElement('span');
            strip.className = 'odo-strip';

            var a = document.createElement('span');
            var b = document.createElement('span');
            // Rolling up: old on top, new below. Rolling down: the other way round.
            a.textContent = up ? (oldChar.trim() || ' ') : newChar;
            b.textContent = up ? newChar : (oldChar.trim() || ' ');
            strip.appendChild(a);
            strip.appendChild(b);
            span.appendChild(strip);
            element.insertBefore(span, element.firstChild);

            var keyframes = up
                ? [{ transform: 'translateY(0)' }, { transform: 'translateY(-50%)' }]
                : [{ transform: 'translateY(-50%)' }, { transform: 'translateY(0)' }];

            animations.push(strip.animate(keyframes, {
                duration: 320,
                delay: changed * 30,
                easing: 'cubic-bezier(0.34, 1.4, 0.64, 1)',
                fill: 'both'
            }).finished);
            changed++;
        }

        Promise.all(animations).then(function () {
            element.textContent = to.trim();
            element.removeAttribute('aria-label');
        });
    }

    function setupOdometers() {
        document.querySelectorAll('[data-odometer]').forEach(function (element) {
            var key = 'odometer:' + element.dataset.odometer;
            var current = element.textContent.trim();
            var previous = null;

            try {
                previous = sessionStorage.getItem(key);
                sessionStorage.setItem(key, current);
            } catch (error) {
                return;
            }

            if (!previous || previous === current || reduceMotion || !element.animate) return;

            roll(element, previous, current);
            var card = element.closest('[data-odometer-card]');
            if (card) card.classList.add('is-changed');
        });
    }

    /* ---------- Shake on a failed submit ---------- */
    function setupShake() {
        document.querySelectorAll('[data-shake]').forEach(function (element) {
            if (reduceMotion) return;
            element.classList.add('shake');
            element.addEventListener('animationend', function () {
                element.classList.remove('shake');
            }, { once: true });
        });
    }

    /* ---------- Dashboards (admin and customer) ----------
       The page scripts toggle .active on tabs and the hidden attribute on
       cards and panels. These observers add motion on top of that without
       changing those scripts. */
    function setupTabIndicator(tabs) {
        var indicator = document.createElement('span');
        indicator.className = 'tab-indicator';
        indicator.setAttribute('aria-hidden', 'true');
        tabs.insertBefore(indicator, tabs.firstChild);

        function place(animate) {
            var active = tabs.querySelector('.status-tab.active');
            if (!active) {
                indicator.style.opacity = '0';
                return;
            }
            if (!animate) indicator.style.transition = 'none';
            indicator.style.opacity = '1';
            indicator.style.width = active.offsetWidth + 'px';
            indicator.style.height = active.offsetHeight + 'px';
            indicator.style.transform = 'translate(' + active.offsetLeft + 'px, ' + active.offsetTop + 'px)';
            if (!animate) {
                indicator.offsetWidth; // apply the jump before turning transitions back on
                indicator.style.transition = '';
            }
        }

        place(false);
        new MutationObserver(function () { place(true); })
            .observe(tabs, { subtree: true, attributes: true, attributeFilter: ['class'] });
        window.addEventListener('resize', function () { place(false); });
        if (document.fonts) document.fonts.ready.then(function () { place(false); });
    }

    function replay(element, className) {
        element.classList.remove(className);
        element.offsetWidth; // restart the animation
        element.classList.add(className);
    }

    function setupDashboards() {
        document.querySelectorAll('.admin-tabs').forEach(setupTabIndicator);
        if (reduceMotion) return;

        var cardBatch = [];
        var cardTimer = null;

        var observer = new MutationObserver(function (mutations) {
            mutations.forEach(function (mutation) {
                var element = mutation.target;
                if (element.hidden) return;

                if (element.classList.contains('request-detail-panel')) {
                    replay(element, 'is-entering');
                } else if (element.classList.contains('request-list-card')) {
                    cardBatch.push(element);
                }
            });

            // Cards shown by one filter click stagger in as a group.
            if (cardBatch.length && !cardTimer) {
                cardTimer = setTimeout(function () {
                    cardBatch.forEach(function (card, index) {
                        card.style.setProperty('--i', Math.min(index, 6));
                        replay(card, 'is-entering');
                    });
                    cardBatch = [];
                    cardTimer = null;
                }, 0);
            }
        });

        document.querySelectorAll('.request-detail-panel, .request-list-card').forEach(function (element) {
            observer.observe(element, { attributes: true, attributeFilter: ['hidden'] });
            element.addEventListener('animationend', function () {
                element.classList.remove('is-entering');
            });
        });

        // Edit mode: the Save button appearing means the fields just became editable.
        document.querySelectorAll('.request-edit-form').forEach(function (form) {
            var save = form.querySelector('.save-request-button');
            if (!save) return;
            new MutationObserver(function () {
                form.classList.toggle('is-editing', !save.hidden);
            }).observe(save, { attributes: true, attributeFilter: ['hidden'] });
        });
    }


    /* ---------- Rotating pill: each word in turn, the pill resizing to fit ---------- */
    function setupRotators() {
        document.querySelectorAll('[data-rotate]').forEach(function (pill) {
            var words = Array.prototype.slice.call(pill.querySelectorAll('.hero-pill-word'));
            if (words.length < 2) return;
            var current = 0;
            var horizontal = parseFloat(getComputedStyle(pill).paddingLeft) * 2 + 3;

            function fit() {
                pill.style.width = (words[current].offsetWidth + horizontal) + 'px';
            }

            words[0].classList.add('is-current');
            fit();
            if (reduceMotion) return;

            var timer = setInterval(next, 2600);
            function next() {
                if (document.hidden) return;
                var leaving = words[current];
                leaving.classList.remove('is-current');
                leaving.classList.add('is-leaving');
                setTimeout(function () { leaving.classList.remove('is-leaving'); }, 520);
                current = (current + 1) % words.length;
                words[current].classList.add('is-current');
                fit();
            }
            window.addEventListener('resize', fit);
            if (document.fonts) document.fonts.ready.then(fit);
            pill.addEventListener('mouseenter', function () { clearInterval(timer); });
            pill.addEventListener('mouseleave', function () { timer = setInterval(next, 2600); });
        });
    }

    /* ---------- Word reveal: words light up as the paragraph scrolls up ---------- */
    function setupWordReveal() {
        if (reduceMotion) return;
        document.querySelectorAll('[data-word-reveal]').forEach(function (paragraph) {
            var text = paragraph.textContent.trim();
            paragraph.setAttribute('aria-label', text);
            paragraph.textContent = '';
            var words = text.split(/\s+/).map(function (word, index) {
                if (index) paragraph.appendChild(document.createTextNode(' '));
                var span = document.createElement('span');
                span.className = 'word';
                span.setAttribute('aria-hidden', 'true');
                span.textContent = word;
                paragraph.appendChild(span);
                return span;
            });
            paragraph.classList.add('is-ready');

            var ticking = false;
            function update() {
                ticking = false;
                var box = paragraph.getBoundingClientRect();
                var view = window.innerHeight;
                // 0 when the top of the paragraph reaches 85% down the screen,
                // 1 once its bottom has risen to 55%: fully read by mid-screen.
                var progress = (view * 0.85 - box.top) / (box.height + view * 0.3);
                var lit = Math.round(Math.max(0, Math.min(1, progress)) * words.length);
                words.forEach(function (word, index) {
                    word.classList.toggle('is-lit', index < lit);
                });
            }
            function onScroll() {
                if (!ticking) {
                    ticking = true;
                    requestAnimationFrame(update);
                }
            }
            window.addEventListener('scroll', onScroll, { passive: true });
            window.addEventListener('resize', onScroll);
            update();
        });
    }

    /* ---------- Services stage ---------- */
    function setupStages() {
        document.querySelectorAll('[data-stage]').forEach(function (stage) {
            var items = Array.prototype.slice.call(stage.querySelectorAll('.stage-item'));
            var tabs = Array.prototype.slice.call(stage.querySelectorAll('.stage-tab'));
            var track = stage.querySelector('.stage-track');
            var count = items.length;
            var active = 0;
            if (count < 2) return;

            stage.classList.add('is-staged');

            function show(index) {
                active = (index + count) % count;
                items.forEach(function (item, i) {
                    var pos = (i - active + count) % count;
                    if (pos > count / 2) pos -= count;
                    item.dataset.pos = pos;
                    item.style.setProperty('--pos', pos);
                    var focused = pos === 0;
                    item.setAttribute('aria-hidden', focused ? 'false' : 'true');
                    item.querySelectorAll('a').forEach(function (link) {
                        if (!link.classList.contains('stage-orb')) link.tabIndex = focused ? 0 : -1;
                    });
                });
                tabs.forEach(function (tab, i) {
                    tab.setAttribute('aria-pressed', i === active ? 'true' : 'false');
                });
                // On phones the tab row scrolls; keep the chosen tab in the middle of it.
                var strip = tabs[active].parentElement;
                if (strip.scrollWidth > strip.clientWidth) {
                    strip.scrollTo({
                        left: tabs[active].offsetLeft - strip.offsetLeft - (strip.clientWidth - tabs[active].offsetWidth) / 2,
                        behavior: reduceMotion ? 'auto' : 'smooth'
                    });
                }
                fitHeight();
            }

            // The track is as tall as the item in focus, so nothing below jumps.
            function fitHeight() {
                var tallest = 0;
                items.forEach(function (item) { tallest = Math.max(tallest, item.offsetHeight); });
                track.style.setProperty('--stage-height', tallest + 'px');
            }

            tabs.forEach(function (tab, i) {
                tab.addEventListener('click', function () { show(i); });
            });
            stage.querySelector('.stage-prev').addEventListener('click', function () { show(active - 1); });
            stage.querySelector('.stage-next').addEventListener('click', function () { show(active + 1); });

            // A side orb brings its service into focus; the focused one opens its page.
            items.forEach(function (item, i) {
                item.querySelector('.stage-orb').addEventListener('click', function (event) {
                    if (item.dataset.pos !== '0') {
                        event.preventDefault();
                        show(i);
                    }
                });
            });

            stage.addEventListener('keydown', function (event) {
                if (event.target.closest('input, textarea')) return;
                if (event.key === 'ArrowLeft') { show(active - 1); }
                if (event.key === 'ArrowRight') { show(active + 1); }
            });

            // Swipe on touch screens.
            var startX = null;
            track.addEventListener('pointerdown', function (event) { startX = event.clientX; });
            track.addEventListener('pointerup', function (event) {
                if (startX === null) return;
                var distance = event.clientX - startX;
                startX = null;
                if (Math.abs(distance) > 50) show(active + (distance < 0 ? 1 : -1));
            });

            window.addEventListener('resize', fitHeight);
            if (document.fonts) document.fonts.ready.then(fitHeight);
            show(0);
        });
    }

    function init() {
        setupRotators();
        setupWordReveal();
        setupStages();
        setupDashboards();
        setupReveal();
        setupBusyButtons();
        setupUndoForms();
        setupRules();
        setupOdometers();
        setupShake();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    window.Site = { showToast: showToast, reduceMotion: reduceMotion };
})();
