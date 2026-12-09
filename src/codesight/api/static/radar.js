(function () {
  const initialEl = document.getElementById("radar-initial-data");
  let currentData = initialEl ? JSON.parse(initialEl.textContent || "{}") : {};
  let chartInstance = null;
  let activeController = null;
  let requestSeq = 0;

  function escapeHtml(raw) {
    return String(raw ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showError(message) {
    const errorEl = document.getElementById("radar-error");
    if (!errorEl) return;
    errorEl.textContent = message;
    errorEl.classList.remove("hidden");
  }

  function clearError() {
    const errorEl = document.getElementById("radar-error");
    if (!errorEl) return;
    errorEl.textContent = "";
    errorEl.classList.add("hidden");
  }

  function syncFilterOptions(data) {
    const repoSelect = document.getElementById("repo-filter");
    if (repoSelect) {
      const repos = Array.isArray(data.available_repos) ? data.available_repos : [];
      const selectedRepo = typeof data.filters_repo === "string" ? data.filters_repo : "";
      repoSelect.replaceChildren();

      const allOpt = document.createElement("option");
      allOpt.value = "";
      allOpt.textContent = "All repositories";
      repoSelect.appendChild(allOpt);

      const seen = new Set([""]);
      for (const repoName of repos) {
        if (!repoName || seen.has(repoName)) continue;
        seen.add(repoName);
        const opt = document.createElement("option");
        opt.value = repoName;
        opt.textContent = repoName;
        repoSelect.appendChild(opt);
      }

      if (selectedRepo && !seen.has(selectedRepo)) {
        const customRepoOpt = document.createElement("option");
        customRepoOpt.value = selectedRepo;
        customRepoOpt.textContent = selectedRepo;
        repoSelect.appendChild(customRepoOpt);
      }
      repoSelect.value = selectedRepo;
    }

    const daysSelect = document.getElementById("days-filter");
    if (daysSelect) {
      const presetDays = new Set(["", "7", "30", "90"]);
      for (const opt of Array.from(daysSelect.options)) {
        if (!presetDays.has(opt.value)) {
          opt.remove();
        }
      }
      const selectedDays = data.filters_days != null ? String(data.filters_days) : "";
      if (selectedDays && !presetDays.has(selectedDays)) {
        const customDaysOpt = document.createElement("option");
        customDaysOpt.value = selectedDays;
        customDaysOpt.textContent = `Last ${selectedDays} days`;
        daysSelect.appendChild(customDaysOpt);
      }
      daysSelect.value = selectedDays;
    }
  }

  function renderChart(trend) {
    const canvas = document.getElementById("debt-trend-chart");
    if (!canvas || typeof Chart === "undefined") return;
    const labels = (trend || []).map((pt) => `#${pt.pr_number}`);
    const scores = (trend || []).map((pt) => pt.debt_score);
    if (chartInstance) {
      chartInstance.data.labels = labels;
      chartInstance.data.datasets[0].data = scores;
      chartInstance.update();
      return;
    }
    chartInstance = new Chart(canvas.getContext("2d"), {
      type: "line",
      data: {
        labels,
        datasets: [{
          label: "Debt Score",
          data: scores,
          borderColor: "#818cf8",
          backgroundColor: "rgba(129, 140, 248, 0.15)",
          borderWidth: 2,
          pointRadius: 4,
          pointBackgroundColor: "#34d399",
          tension: 0.25,
          fill: true,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: {
          y: { min: 0, max: 100, grid: { color: "rgba(51, 65, 85, 0.5)" }, ticks: { color: "#94a3b8" } },
          x: { grid: { color: "rgba(51, 65, 85, 0.3)" }, ticks: { color: "#94a3b8" } },
        },
        plugins: { legend: { display: false } },
      },
    });
  }

  function renderDashboard(data) {
    syncFilterOptions(data);

    const kpis = data.kpis || {};
    document.getElementById("kpi-debt-score").textContent =
      kpis.avg_debt_score != null ? kpis.avg_debt_score.toFixed(1) : "—";
    document.getElementById("kpi-total-reviews").textContent =
      `${kpis.total_reviews ?? 0} completed PR reviews`;
    document.getElementById("kpi-acceptance-rate").textContent =
      kpis.acceptance_rate_pct != null ? `${kpis.acceptance_rate_pct.toFixed(1)}%` : "—";
    document.getElementById("kpi-acceptance-counts").textContent =
      `${kpis.accepted_suggestions ?? 0} / ${kpis.evaluated_suggestions ?? 0} merged suggestions`;
    document.getElementById("kpi-latency").textContent =
      kpis.avg_latency_ms != null ? `${(kpis.avg_latency_ms / 1000).toFixed(1)}s` : "—";
    document.getElementById("kpi-tokens-saved").textContent =
      kpis.avg_tokens_saved_pct != null ? `${kpis.avg_tokens_saved_pct.toFixed(1)}%` : "—";

    const emptyEl = document.getElementById("empty-state");
    if (emptyEl) {
      emptyEl.classList.toggle("hidden", (kpis.total_reviews ?? 0) > 0);
    }

    const hotspotsBody = document.getElementById("hotspots-tbody");
    if (hotspotsBody) {
      const hotspots = data.hotspots || [];
      hotspotsBody.innerHTML = hotspots.length
        ? hotspots.map((item) => `
          <tr>
            <td class="py-2.5 pr-2 font-mono text-slate-200 truncate max-w-[180px]" title="${escapeHtml(item.repo_full_name)} — ${escapeHtml(item.file_path)}">
              <div class="truncate">${escapeHtml(item.file_path)}</div>
              <div class="text-[11px] font-sans text-slate-400 truncate">${escapeHtml(item.repo_full_name)}</div>
            </td>
            <td class="py-2.5 text-right whitespace-nowrap">
              <span class="text-slate-100 font-semibold">${item.finding_count}</span>
              ${item.critical_count > 0 ? `<span class="ml-1 text-rose-400">(${item.critical_count}C)</span>` : ""}
            </td>
            <td class="py-2.5 text-right text-slate-300 whitespace-nowrap">${item.accepted_count}/${item.evaluated_count}</td>
            <td class="py-2.5 text-right whitespace-nowrap space-x-2">
              <a href="${escapeHtml(item.latest_pr_url)}" target="_blank" rel="noopener noreferrer" class="text-indigo-400 hover:text-indigo-300 underline">PR</a>
              ${item.latest_trace_url ? `<a href="${escapeHtml(item.latest_trace_url)}" target="_blank" rel="noopener noreferrer" class="text-emerald-400 hover:text-emerald-300 underline">Trace</a>` : ""}
            </td>
          </tr>`).join("")
        : `<tr><td colspan="4" class="py-6 text-center text-slate-400">No hotspot findings yet</td></tr>`;
    }

    const recentBody = document.getElementById("recent-prs-tbody");
    if (recentBody) {
      const prs = data.recent_prs || [];
      recentBody.innerHTML = prs.length
        ? prs.map((pr) => `
          <tr class="hover:bg-slate-800/40">
            <td class="py-2.5 pr-3">
              <a href="${escapeHtml(pr.pr_url)}" target="_blank" rel="noopener noreferrer" class="font-medium text-indigo-400 hover:text-indigo-300">
                ${escapeHtml(pr.repo_full_name)}#${pr.pr_number}
              </a>
              <span class="ml-2 text-xs font-mono text-slate-400">${escapeHtml((pr.head_sha || "").slice(0, 7))}</span>
            </td>
            <td class="py-2.5 text-right font-semibold text-white">${pr.debt_score != null ? pr.debt_score : "—"}</td>
            <td class="py-2.5 text-right font-mono text-xs">
              <span class="text-rose-400">${pr.critical_count}</span> /
              <span class="text-amber-400">${pr.warning_count}</span> /
              <span class="text-sky-400">${pr.info_count}</span>
            </td>
            <td class="py-2.5 text-right text-violet-300">${pr.tokens_saved_pct != null ? `${pr.tokens_saved_pct.toFixed(1)}%` : "—"}</td>
            <td class="py-2.5 text-right text-slate-300">${pr.latency_ms != null ? `${(pr.latency_ms / 1000).toFixed(1)}s` : "—"}</td>
            <td class="py-2.5 text-right whitespace-nowrap text-xs space-x-3">
              <a href="${escapeHtml(pr.pr_url)}" target="_blank" rel="noopener noreferrer" class="text-indigo-400 hover:text-indigo-300 underline">GitHub PR</a>
              ${pr.langfuse_url ? `<a href="${escapeHtml(pr.langfuse_url)}" target="_blank" rel="noopener noreferrer" class="text-emerald-400 hover:text-emerald-300 underline">Langfuse</a>` : `<span class="text-slate-400">—</span>`}
            </td>
          </tr>`).join("")
        : `<tr><td colspan="6" class="py-6 text-center text-slate-400">No completed PR reviews yet</td></tr>`;
    }

    renderChart(data.trend || []);
  }

  async function fetchFilteredMetrics() {
    if (activeController) {
      activeController.abort();
    }
    const controller = new AbortController();
    activeController = controller;
    requestSeq += 1;
    const seq = requestSeq;

    const repoVal = document.getElementById("repo-filter")?.value || "";
    const daysVal = document.getElementById("days-filter")?.value || "";
    const params = new URLSearchParams();
    if (repoVal) params.set("repo", repoVal);
    if (daysVal) params.set("days", daysVal);
    const queryStr = params.toString();
    const apiUrl = queryStr ? `/api/v1/metrics/radar?${queryStr}` : "/api/v1/metrics/radar";
    const pageUrl = queryStr ? `/radar?${queryStr}` : "/radar";

    try {
      const resp = await fetch(apiUrl, {
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      if (seq !== requestSeq) return;
      if (!resp.ok) {
        let errorMsg = `Failed to refresh radar metrics (HTTP ${resp.status}).`;
        try {
          const payload = await resp.json();
          if (payload && typeof payload.detail === "string" && payload.detail.trim()) {
            errorMsg = payload.detail;
          }
        } catch (_parseErr) {
          // Keep generic HTTP error banner when error payload is non-JSON.
        }
        showError(errorMsg);
        return;
      }

      const nextData = await resp.json();
      if (seq !== requestSeq) return;
      currentData = nextData;
      clearError();
      window.history.replaceState({}, "", pageUrl);
      renderDashboard(currentData);
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== requestSeq) return;
      console.error("Failed to refresh radar metrics", err);
      showError("Unable to reach Radar metrics API. Showing last loaded metrics.");
    } finally {
      if (activeController === controller) {
        activeController = null;
      }
    }
  }

  const form = document.getElementById("radar-filter-form");
  if (form) {
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      fetchFilteredMetrics();
    });
  }
  document.getElementById("repo-filter")?.addEventListener("change", fetchFilteredMetrics);
  document.getElementById("days-filter")?.addEventListener("change", fetchFilteredMetrics);

  renderChart(currentData.trend || []);
})();
