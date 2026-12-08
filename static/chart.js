/* Spending chart: crosshair + tooltip that snap to the nearest month.
   Works with mouse, touch and keyboard (each month is a focusable node). */
(function () {
    document.querySelectorAll("[data-chart]").forEach(function (root) {
        var svg = root.querySelector("svg");
        var nodes = Array.prototype.slice.call(root.querySelectorAll(".chart-node"));
        var cross = root.querySelector("[data-crosshair]");
        var tip = root.querySelector("[data-tooltip]");
        var tipValue = root.querySelector("[data-tip-value]");
        var tipLabel = root.querySelector("[data-tip-label]");
        var tipChange = root.querySelector("[data-tip-change]");
        var viewWidth = svg.viewBox.baseVal.width;
        var viewHeight = svg.viewBox.baseVal.height;

        function show(node) {
            nodes.forEach(function (n) { n.classList.toggle("is-active", n === node); });
            var x = parseFloat(node.dataset.x), y = parseFloat(node.dataset.y);
            cross.setAttribute("x1", x);
            cross.setAttribute("x2", x);
            cross.classList.add("is-visible");
            // textContent only: labels come from data, never parsed as HTML.
            tipValue.textContent = node.dataset.value;
            tipLabel.textContent = node.dataset.label;
            var change = node.dataset.change;
            tipChange.textContent = change === "" ? "" :
                (Number(change) > 0 ? "▲ " + Number(change).toLocaleString() + "% vs previous month"
                 : Number(change) < 0 ? "▼ " + Math.abs(change).toLocaleString() + "% vs previous month"
                 : "No change vs previous month");
            tip.hidden = false;
            var box = svg.getBoundingClientRect();
            var scaleX = box.width / viewWidth, scaleY = box.height / viewHeight;
            var left = x * scaleX, top = y * scaleY;
            var tipW = tip.offsetWidth;
            left = Math.min(Math.max(left - tipW / 2, 0), box.width - tipW);
            tip.style.left = left + "px";
            tip.style.top = Math.max(top - tip.offsetHeight - 14, 0) + "px";
        }

        function hide() {
            nodes.forEach(function (n) { n.classList.remove("is-active"); });
            cross.classList.remove("is-visible");
            tip.hidden = true;
        }

        function nearest(clientX) {
            var box = svg.getBoundingClientRect();
            var x = (clientX - box.left) * viewWidth / box.width;
            var best = nodes[0];
            nodes.forEach(function (n) {
                if (Math.abs(n.dataset.x - x) < Math.abs(best.dataset.x - x)) best = n;
            });
            return best;
        }

        svg.addEventListener("pointermove", function (e) { show(nearest(e.clientX)); });
        svg.addEventListener("pointerleave", function () {
            if (!root.contains(document.activeElement)) hide();
        });
        nodes.forEach(function (n, i) {
            n.addEventListener("focus", function () { show(n); });
            n.addEventListener("blur", hide);
            n.addEventListener("keydown", function (e) {
                var next = e.key === "ArrowRight" ? nodes[i + 1] : e.key === "ArrowLeft" ? nodes[i - 1] : null;
                if (next) { e.preventDefault(); next.focus(); }
                if (e.key === "Escape") { n.blur(); }
            });
        });
    });
})();
