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
 *  - SCROLL_IN (list below)    sections below the fold rise into place as they scroll in
 *  - scroll depth              the home hero and statement move with the scroll for depth
 *  - travelling orb            the dot circling the logo leaves its orbit and rides down the
 *                              page as you scroll, stopping at each section (ORB_STOPS)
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

    /* ---------- Sections rise in as they scroll into view ----------
       Only things that start below the fold wait; anything already on screen
       at load is left alone, so nothing visible ever blinks out. Items that
       arrive together go top to bottom, 70ms apart. Once an item has landed
       its classes come off, so its own hover and transition rules apply again. */
    var SCROLL_IN = [
        '.statement-mark',
        '.stage-title', '.stage-track', '.stage-controls',
        '.account-panel > *',
        '.site-footer > *', '.home-footer',
        '.work-gallery-heading', '.carousel', '.work-photo-empty',
        '.service-request-heading', '.request-form-card', '.request-sidebar > *',
        '.auth-page main > section'
    ];

    function setupScrollIn() {
        if (reduceMotion || !('IntersectionObserver' in window)) return;

        var waiting = [];
        document.querySelectorAll(SCROLL_IN.join(',')).forEach(function (el) {
            if (el.getBoundingClientRect().top < document.documentElement.clientHeight * 0.95) return;
            el.classList.add('scroll-wait');
            waiting.push(el);
        });
        if (!waiting.length) return;

        function landed(el) {
            el.classList.remove('scroll-wait', 'scroll-in');
            el.style.removeProperty('--scroll-delay');
        }

        var observer = new IntersectionObserver(function (entries) {
            var arriving = entries
                .filter(function (entry) { return entry.isIntersecting; })
                .map(function (entry) { return entry.target; })
                .sort(function (a, b) {
                    return a.getBoundingClientRect().top - b.getBoundingClientRect().top;
                });

            arriving.forEach(function (el, index) {
                observer.unobserve(el);
                var delay = Math.min(index, 5) * 70;
                el.style.setProperty('--scroll-delay', delay + 'ms');
                el.classList.add('scroll-in');
                // Clean up when the rise ends (with a fallback if no transition fires).
                el.addEventListener('transitionend', function done(event) {
                    if (event.target !== el || event.propertyName !== 'transform') return;
                    el.removeEventListener('transitionend', done);
                    landed(el);
                });
                setTimeout(function () { landed(el); }, delay + 1200);
            });
        }, { threshold: 0, rootMargin: '0px 0px -12% 0px' });

        waiting.forEach(function (el) { observer.observe(el); });
    }

    /* ---------- Scroll depth on the home page ----------
       Sets a 0 to 1 progress value as a CSS variable; world.css turns it into
       movement with the individual translate/scale properties, which stack on
       top of the existing float and orbit animations instead of replacing them. */
    function setupScrollDepth() {
        var hero = document.querySelector('.hero-stage');
        var statement = document.querySelector('.statement');
        if (reduceMotion || (!hero && !statement)) return;

        var queued = false;

        function clamp(value) { return Math.max(0, Math.min(1, value)); }

        function update() {
            queued = false;
            var view = document.documentElement.clientHeight;

            if (hero) {
                var heroBox = hero.getBoundingClientRect();
                if (heroBox.bottom > 0) {
                    hero.style.setProperty('--hero-p', clamp(-heroBox.top / heroBox.height).toFixed(4));
                }
            }
            if (statement) {
                var box = statement.getBoundingClientRect();
                if (box.bottom > 0 && box.top < view) {
                    statement.style.setProperty('--statement-p', clamp((view - box.top) / (view + box.height)).toFixed(4));
                }
            }
        }

        function queue() {
            if (queued) return;
            queued = true;
            requestAnimationFrame(update);
        }

        window.addEventListener('scroll', queue, { passive: true });
        window.addEventListener('resize', queue);
        update();
    }

    /* ---------- Travelling orb ----------
       The small dot on the hero orbit breaks away when you start scrolling and
       rides down the page, stopping at each section marker in turn. Each stop is
       reached when it gets to the middle of the screen. Between stops the orb
       drifts down at the scroll's own pace, so it holds a steady height on
       screen, while it arcs out to a side margin and back in (alternating
       sides), so it weaves down the page instead of crossing the text.
       It follows the scroll directly, so it never lags or overshoots, and it
       goes back the same way when you scroll up.

       Stops are [selector, where]:
         'center'  on the element's middle
         'edge'    the top-right of a round mark
         'before'  just left of a heading's first line
         'become'  the orb grows into the element itself (the statement icon and
                   the service sphere), then shrinks back into a dot as you
                   scroll on. The real element is hidden while the orb stands in
                   for it, and shown again the moment the two match exactly.
       Missing stops are skipped; selectors are looked up again on every frame,
       so the service sphere follows whichever service is in focus. */
    var ORB_START = [
        ['[data-orb-start]', 'center'],
        ['.service-page-heading .service-icon', 'edge']
    ];
    var ORB_STOPS = [
        ['.statement-mark', 'become'],
        ['.services-stage.is-staged .stage-item[data-pos="0"] .stage-orb', 'become'],
        ['.account-panel h2', 'before'],
        ['.site-footer strong', 'before'],
        ['.work-gallery-heading h2', 'before'],
        ['.service-request-heading h2', 'before'],
        ['.home-footer strong', 'before']
    ];

    var ORB_GAP = 160;       // least scrolling (px) between two stops
    var ORB_DOT = 9;         // the dot's size (px)
    var MORPH_HOLD = 50;     // scroll (px) either side of a 'become' stop where it stays the icon
    var MORPH_SPAN = 0.42;   // ...and how far (share of the screen height) it takes to shrink back

    function setupTravelOrb() {
        if (reduceMotion) return;

        function find(list) {
            return list.map(function (entry) {
                var el = document.querySelector(entry[0]);
                return el && { selector: entry[0], el: el, mode: entry[1] };
            }).filter(Boolean);
        }

        var start = find(ORB_START)[0];
        var stops = find(ORB_STOPS);
        if (!start || !stops.length) return;
        var points = [start].concat(stops);

        var heroDot = start.mode === 'center' ? start.el : null;
        var dark = document.querySelector('.hero-stage');

        var orb = document.createElement('span');
        orb.className = 'travel-orb';
        orb.setAttribute('aria-hidden', 'true');
        document.body.appendChild(orb);

        // The orb's grown-up form: a copy of the look of whichever icon it is becoming.
        var morph = document.createElement('span');
        morph.className = 'travel-morph';
        morph.setAttribute('aria-hidden', 'true');
        document.body.appendChild(morph);

        // While the orb stands in for a link (the service sphere), pressing it at any
        // size does what pressing the real one would.
        var standingFor = null;
        morph.addEventListener('click', function () {
            if (standingFor) standingFor.click();
        });

        points.forEach(function (point) {
            point.fontSize = parseFloat(getComputedStyle(point.el).fontSize) || 16;
        });

        function clamp(value) { return Math.max(0, Math.min(1, value)); }

        function easeInOut(t) {
            return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
        }

        // Where the orb sits for a stop, in page (not screen) coordinates.
        function locate(point, scrollY) {
            if (point.mode === 'become') {
                point.el = document.querySelector(point.selector) || point.el;
            }
            var box = point.el.getBoundingClientRect();
            if (point.mode === 'center' || point.mode === 'become') {
                return { x: box.left + box.width / 2, y: box.top + box.height / 2 + scrollY };
            }
            if (point.mode === 'edge') {
                var radius = box.width / 2;
                return {
                    x: box.left + radius + radius * 0.7071,
                    y: box.top + box.height / 2 - radius * 0.7071 + scrollY
                };
            }
            return { x: Math.max(10, box.left - 18), y: box.top + point.fontSize * 0.62 + scrollY };
        }

        // Copy an icon's look (resolved colours, gradient, shadow, border, glyph) onto the morph.
        var dressedAs = null;
        var size = ORB_DOT;
        function dressAs(el) {
            if (el === dressedAs) return;
            dressedAs = el;
            var style = getComputedStyle(el);
            size = el.offsetWidth || ORB_DOT;
            morph.style.width = morph.style.height = size + 'px';
            morph.style.backgroundColor = style.backgroundColor;
            morph.style.backgroundImage = style.backgroundImage;
            morph.style.boxShadow = style.boxShadow;
            morph.style.border = style.borderTopWidth + ' ' + style.borderTopStyle + ' ' + style.borderTopColor;
            morph.style.color = style.color;

            morph.textContent = '';
            var glyph = el.querySelector('svg');
            if (glyph) {
                var glyphStyle = getComputedStyle(glyph);
                var shrink = el.getBoundingClientRect().width / size || 1;
                var copy = glyph.cloneNode(true);
                copy.removeAttribute('style');
                copy.style.width = copy.style.height = (glyph.getBoundingClientRect().width / shrink) + 'px';
                copy.style.strokeWidth = glyphStyle.strokeWidth;
                morph.appendChild(copy);
            }
        }

        function update() {
            var scrollY = window.scrollY;
            // clientHeight, not innerHeight: it stays put while a phone's address bar slides.
            var view = document.documentElement.clientHeight;
            var maxScroll = Math.max(1, document.documentElement.scrollHeight - view);

            // Each stop's scroll position: when it reaches the middle of the screen.
            // Stops already above the middle at the top of the page, or too near the
            // bottom to get there, would share a spot and be skipped. So every stop
            // gets at least ORB_GAP px of scrolling after the one before, and if that
            // runs past the end of the page the whole schedule is squeezed to fit.
            var spots = points.map(function (point) { return locate(point, scrollY); });
            var last = spots.length - 1;
            var at = [0];
            for (var i = 1; i <= last; i++) {
                at.push(Math.max(spots[i].y - view * 0.5, at[i - 1] + ORB_GAP));
            }
            if (at[last] > maxScroll) {
                var squeeze = maxScroll / at[last];
                at = at.map(function (value) { return value * squeeze; });
            }

            var x, y, docked = false, index = 0;
            if (scrollY >= at[last]) {
                index = last;
                x = spots[index].x; y = spots[index].y; docked = true;
            } else {
                while (index < last - 1 && scrollY >= at[index + 1]) index++;
                var from = spots[index], to = spots[index + 1];
                var span = at[index + 1] - at[index];
                var t = span > 0 ? clamp((scrollY - at[index]) / span) : 1;
                // Each leg swings out into a side margin (alternating sides) so the
                // orb weaves down the page instead of crossing the text.
                var width = document.documentElement.clientWidth;
                var gutter = Math.max(14, width * 0.04);
                var side = index % 2 === 0 ? width - gutter : gutter;
                var straight = from.x + (to.x - from.x) * easeInOut(t);
                var swing = Math.sin(Math.PI * t);
                x = straight + (side - straight) * swing * 0.92;
                y = from.y + (to.y - from.y) * t - swing * 40;
                docked = scrollY - at[index] < 36 || at[index + 1] - scrollY < 36;
            }

            // How far the orb has grown into the nearest 'become' stop: 1 within
            // MORPH_HOLD of it, falling to 0 over MORPH_SPAN of the screen.
            var grow = 0, target = null, home = null;
            var range = view * MORPH_SPAN;
            for (i = 1; i <= last; i++) {
                if (points[i].mode !== 'become') continue;
                var amount = clamp(1 - (Math.abs(scrollY - at[i]) - MORPH_HOLD) / range);
                if (amount > grow) { grow = amount; target = points[i].el; home = spots[i]; }
            }

            var away = !heroDot || scrollY > 4;
            var screenY = y - scrollY;

            if (target && grow > 0) {
                dressAs(target);
                // Slide from the dot's path onto the icon's own spot, getting there
                // before it is fully grown, so most of the growing happens in place
                // instead of over the text it passes on the way.
                var settle = easeInOut(clamp(grow * 1.6));
                var cx = x + (home.x - x) * settle;
                var cy = (y + (home.y - y) * settle) - scrollY;
                var scale = ORB_DOT / size + (1 - ORB_DOT / size) * easeInOut(grow);
                morph.style.transform = 'translate3d(' + (cx - size / 2).toFixed(1) + 'px,' +
                    (cy - size / 2).toFixed(1) + 'px,0) scale(' + scale.toFixed(4) + ')';
                // The dot hands over to the morph in the first quarter of the growth.
                var shown = clamp(grow / 0.25);
                // Fully grown, the morph steps aside for the real icon.
                morph.style.opacity = grow >= 1 ? 0 : shown;
                orb.style.opacity = 1 - shown;
                standingFor = grow < 1 && shown > 0.5 ? target.closest('a, button') : null;
            } else {
                morph.style.opacity = 0;
                orb.style.opacity = '';
                standingFor = null;
            }
            morph.classList.toggle('is-pressable', !!standingFor);

            // The real 'become' icons are hidden whenever the orb isn't fully one of
            // them, so they are only ever seen as something the orb turns into. Fully
            // grown, the real one shows (and works) in place of the copy. At the top
            // of the page, before the orb sets off, everything shows as normal.
            var hidden = [];
            if (away) {
                points.forEach(function (point) {
                    if (point.mode === 'become' && !(point.el === target && grow >= 1)) hidden.push(point.el);
                });
            }
            document.querySelectorAll('.orb-borrowed').forEach(function (el) {
                if (hidden.indexOf(el) < 0) el.classList.remove('orb-borrowed');
            });
            hidden.forEach(function (el) { el.classList.add('orb-borrowed'); });

            orb.style.transform = 'translate3d(' + (x - ORB_DOT / 2).toFixed(1) + 'px,' + (screenY - ORB_DOT / 2).toFixed(1) + 'px,0)';

            // At the very top the real dot keeps orbiting; once you scroll, the orb takes over.
            orb.classList.toggle('is-visible', away && screenY > -20 && screenY < view + 20);
            if (heroDot) heroDot.classList.toggle('is-away', away);
            orb.classList.toggle('is-docked', away && docked && index > 0);
            orb.classList.toggle('on-dark', !!dark && screenY < dark.getBoundingClientRect().bottom);
        }

        // Keep following for a moment after scrolling stops, while sections settle in
        // (and after a click, since switching services changes which sphere is in focus).
        var lastMove = 0, running = false;
        function follow() {
            update();
            if (performance.now() - lastMove < 900) {
                requestAnimationFrame(follow);
            } else {
                running = false;
            }
        }
        function wake() {
            lastMove = performance.now();
            update();
            if (!running) { running = true; requestAnimationFrame(follow); }
        }

        window.addEventListener('scroll', wake, { passive: true });
        window.addEventListener('resize', wake);
        window.addEventListener('load', wake);
        document.addEventListener('click', wake);
        document.addEventListener('keydown', wake);
        if ('ResizeObserver' in window) new ResizeObserver(wake).observe(document.body);
        wake();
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
                var view = document.documentElement.clientHeight;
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
        setupScrollIn();
        setupScrollDepth();
        setupTravelOrb();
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
