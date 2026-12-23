// App analytics card on the app details page (templates/common/app_stats_card.html).
// Selecting a day's bar shows that day's stats; selecting it again, or "Show all days", shows the whole period.
(function () {
    const card = document.getElementById("app-stats-card");
    const dataElement = document.getElementById("app-stats-data");
    if (!card || !dataElement) {
        return;
    }

    // AppStats.client_data in apps/types_/app_stats.py
    const data = JSON.parse(dataElement.textContent);
    const period = data.period;
    const daily = data.daily;
    const label = card.querySelector("[data-stats-label]");
    const resetButton = card.querySelector("[data-stats-reset]");
    const dayButtons = card.querySelectorAll(".app-stats-day");
    const emptyText = { top_countries: "No visits", top_paths: "No page views" };
    let selectedIndex = null;

    // Same markup as templates/common/app_stats_card_row.html
    function buildRow(item, monospace) {
        const fragment = document.createDocumentFragment();

        const name = document.createElement("dt");
        name.className = "col-5 col-sm-4 fw-normal text-truncate" + (monospace ? " font-monospace" : "");
        name.title = item.name;
        name.textContent = item.name;

        const value = document.createElement("dd");
        value.className = "col-7 col-sm-8 d-flex align-items-center gap-2 mb-1";

        const progress = document.createElement("div");
        progress.className = "progress flex-grow-1";
        progress.style.height = "6px";
        progress.setAttribute("role", "progressbar");
        progress.setAttribute("aria-label", item.name);
        progress.setAttribute("aria-valuenow", item.percent);
        progress.setAttribute("aria-valuemin", "0");
        progress.setAttribute("aria-valuemax", "100");

        const bar = document.createElement("div");
        bar.className = "progress-bar";
        bar.style.width = item.percent + "%";
        progress.appendChild(bar);

        const count = document.createElement("span");
        count.className = "text-muted";
        count.style.minWidth = "2.5rem";
        count.textContent = item.count;

        value.append(progress, count);
        fragment.append(name, value);
        return fragment;
    }

    function renderList(key, items) {
        const list = card.querySelector('[data-stats-list="' + key + '"]');
        if (!list || !items) {
            return;
        }
        list.replaceChildren();
        if (items.length === 0) {
            const empty = document.createElement("dd");
            empty.className = "col-12 text-muted mb-1";
            empty.textContent = emptyText[key];
            list.appendChild(empty);
            return;
        }
        items.forEach(function (item) {
            list.appendChild(buildRow(item, key === "top_paths"));
        });
    }

    function render(stats, labelText) {
        card.querySelector('[data-stat="visits"]').textContent = stats.visits;
        card.querySelector('[data-stat="unique_visitors"]').textContent =
            stats.unique_visitors === null ? "–" : stats.unique_visitors;
        card.querySelector('[data-stat="bounce_rate"]').textContent =
            stats.bounce_rate === null ? "–" : stats.bounce_rate + "%";
        renderList("top_countries", stats.top_countries);
        renderList("top_paths", stats.top_paths);
        label.textContent = labelText;
    }

    function select(index) {
        selectedIndex = index;
        dayButtons.forEach(function (button, i) {
            const isSelected = i === index;
            button.setAttribute("aria-pressed", isSelected ? "true" : "false");
            // Dim the other days while one is selected
            button.querySelector(".app-stats-bar").style.opacity = index === null || isSelected ? "" : "0.35";
        });
        resetButton.classList.toggle("d-none", index === null);
        if (index === null) {
            render(period, label.dataset.periodLabel);
        } else {
            render(daily[index], daily[index].date);
        }
    }

    dayButtons.forEach(function (button) {
        button.addEventListener("click", function () {
            const index = Number(button.dataset.dayIndex);
            select(index === selectedIndex ? null : index);
        });
    });
    resetButton.addEventListener("click", function () {
        select(null);
    });
})();
