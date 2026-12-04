/*
 * Work photo row on the service pages.
 *
 *  - Every photo stays on screen, left to right in order.
 *  - The current photo is the largest; the further a photo is from it,
 *    the smaller it gets. JS only sets each photo's distance (data-dist);
 *    the sizes live in the CSS.
 *  - Click a smaller photo, use the arrows, the left/right keys, or swipe
 *    the row to change which photo is the main one.
 */
(function () {
    'use strict';

    document.querySelectorAll('[data-carousel]').forEach(function (carousel) {
        var row = carousel.querySelector('.carousel-row');
        var slides = Array.prototype.slice.call(carousel.querySelectorAll('.carousel-slide'));
        var prev = carousel.querySelector('.carousel-prev');
        var next = carousel.querySelector('.carousel-next');
        var counter = carousel.querySelector('.carousel-counter');
        var caption = carousel.querySelector('.carousel-caption');
        var last = slides.length - 1;
        var current = 0;

        carousel.classList.add('is-ready');
        carousel.style.setProperty('--count', slides.length);

        function show(index) {
            current = Math.max(0, Math.min(last, index));

            slides.forEach(function (slide, i) {
                var distance = Math.abs(i - current);
                slide.dataset.dist = Math.min(distance, 3);
                slide.classList.toggle('is-current', i === current);
                slide.setAttribute('aria-current', i === current ? 'true' : 'false');
                slide.title = i === current ? '' : 'Show photo ' + (i + 1);
            });

            if (prev) prev.disabled = current === 0;
            if (next) next.disabled = current === last;
            if (counter) counter.textContent = (current + 1) + ' / ' + slides.length;
            if (caption) caption.textContent = slides[current].dataset.caption;
        }

        if (slides.length < 2) {
            show(0);
            return;
        }

        prev.addEventListener('click', function () { show(current - 1); });
        next.addEventListener('click', function () { show(current + 1); });

        carousel.addEventListener('keydown', function (event) {
            if (event.key === 'ArrowLeft') { show(current - 1); event.preventDefault(); }
            if (event.key === 'ArrowRight') { show(current + 1); event.preventDefault(); }
            if (event.key === 'Home') { show(0); event.preventDefault(); }
            if (event.key === 'End') { show(last); event.preventDefault(); }
        });

        /* ---------- Click a photo, or swipe the row ---------- */
        var pointerId = null;
        var startX = 0;
        var startTime = 0;

        row.addEventListener('pointerdown', function (event) {
            if (event.button !== 0) return;
            pointerId = event.pointerId;
            startX = event.clientX;
            startTime = event.timeStamp;
        });

        function release(event) {
            if (event.pointerId !== pointerId) return;
            pointerId = null;
            if (event.type === 'pointercancel') return;

            var distance = event.clientX - startX;
            var velocity = distance / Math.max(1, event.timeStamp - startTime); // px per ms

            if (distance < -50 || (distance < -20 && velocity < -0.4)) {
                show(current + 1);
            } else if (distance > 50 || (distance > 20 && velocity > 0.4)) {
                show(current - 1);
            } else if (Math.abs(distance) < 8) {
                var slide = event.target.closest('.carousel-slide');
                if (slide) show(slides.indexOf(slide));
            }
        }

        row.addEventListener('pointerup', release);
        row.addEventListener('pointercancel', release);

        show(0);
    });
})();
