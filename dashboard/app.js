const currency = new Intl.NumberFormat("en-GB", {
  style: "currency",
  currency: "GBP",
  maximumFractionDigits: 2,
});

const number = new Intl.NumberFormat("en-GB", {
  maximumFractionDigits: 2,
});

const pct = new Intl.NumberFormat("en-GB", {
  maximumFractionDigits: 2,
  minimumFractionDigits: 0,
});

let dashboardData = null;

function byId(id) {
  return document.getElementById(id);
}

function apiUrl(path) {
  const url = new URL(path, window.location.origin);
  return `${url.pathname}${url.search}`;
}

function signedClass(value) {
  if (value > 0) return "positive";
  if (value < 0) return "negative";
  return "neutral";
}

function formatSignedCurrency(value) {
  const prefix = value > 0 ? "+" : "";
  return `${prefix}${currency.format(value)}`;
}

function formatSignedPct(value) {
  const prefix = value > 0 ? "+" : "";
  return `${prefix}${pct.format(value)}%`;
}

function formatRate(value) {
  return value == null ? "n/a" : `${pct.format(value * 100)}%`;
}

function formatPlainPct(value) {
  return value == null ? "n/a" : `${pct.format(value)}%`;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function safeExternalUrl(value) {
  try {
    const url = new URL(String(value || ""));
    if (url.protocol !== "https:" || url.username || url.password) return "";
    return url.href;
  } catch (_error) {
    return "";
  }
}

function externalLink(value, label) {
  const url = safeExternalUrl(value);
  const text = escapeHtml(label);
  return url
    ? `<a href="${escapeHtml(url)}" target="_blank" rel="noreferrer">${text}</a>`
    : text;
}

function initTabs() {
  const buttons = Array.from(document.querySelectorAll("[data-tab-target]"));
  const panels = Array.from(document.querySelectorAll("[data-tab-panel]"));
  buttons.forEach((button) => {
    button.addEventListener("click", () => {
      const target = button.dataset.tabTarget;
      buttons.forEach((item) => item.classList.toggle("active", item === button));
      panels.forEach((panel) => {
        panel.classList.toggle("active", panel.dataset.tabPanel === target);
      });
      if (target === "positions") {
        loadPriceCharts();
      }
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });
}

function renderMetrics(data) {
  const s = data.summary;
  const synthetic = data.showcase?.synthetic_data_only === true;
  const metrics = [
    {
      label: synthetic ? "Synthetic balance" : "Paper balance",
      value: currency.format(s.capitalAfter),
      detail: synthetic
        ? "Invented fixture value for UI verification"
        : `${formatSignedCurrency(s.totalPnl)} from ${currency.format(data.startingCapitalGbp)}`,
      tone: signedClass(s.totalPnl),
    },
    {
      label: synthetic ? "Fixture P/L" : "Total P/L",
      value: formatSignedPct(s.totalPnlPct),
      detail: synthetic ? "Arbitrary test value—not performance" : "Trading P/L before API operating cost",
      tone: signedClass(s.totalPnlPct),
    },
    {
      label: synthetic ? "Fixture after cost" : "After AI cost",
      value: formatSignedCurrency(s.afterApiCostPnl),
      detail: synthetic ? "Invented cost-path example" : "Paper P/L less estimated OpenAI cost",
      tone: signedClass(s.afterApiCostPnl),
    },
    {
      label: synthetic ? "Fixture drawdown" : "Max drawdown",
      value: formatSignedPct(s.maxDrawdownPct),
      detail: synthetic ? "One invented UI scenario" : `${s.completedSessions} completed sessions`,
      tone: signedClass(s.maxDrawdownPct),
    },
    {
      label: synthetic ? "Fixture win rate" : "Overall win rate",
      value: formatRate(s.overallWinRate),
      detail: synthetic ? "Invented outcomes only" : `${s.overallWins || 0}/${s.overallForecasts || 0} forecasts correct`,
      tone: (s.overallWinRate || 0) >= 0.5 ? "positive" : "negative",
    },
    {
      label: synthetic ? "Funded fixture rate" : "Allocated win rate",
      value: formatRate(s.allocatedWinRate),
      detail: synthetic ? "Invented allocation-path outcomes" : `${s.allocatedWins || 0}/${s.allocatedForecasts || 0} funded picks correct`,
      tone: (s.allocatedWinRate || 0) >= 0.5 ? "positive" : "negative",
    },
    {
      label: synthetic ? "Fixture return split" : "Avg winner / loser",
      value: `${formatPlainPct(s.averageWinnerPct)} / ${formatPlainPct(s.averageLoserPct)}`,
      detail: synthetic ? "Invented outcome values" : "Average signed return on funded picks",
      tone: (s.payoffRatio || 0) >= 1 ? "positive" : "negative",
    },
    {
      label: synthetic ? "Fixture payoff" : "Win/loss payoff",
      value: s.payoffRatio == null ? "n/a" : `${number.format(s.payoffRatio)}x`,
      detail: synthetic ? "Calculation-path example" : "Average winner divided by average loser size",
      tone: (s.payoffRatio || 0) >= 1 ? "positive" : "negative",
    },
    {
      label: synthetic ? "Fixture Brier" : "Latest Brier",
      value: number.format(s.latestBrierScore),
      detail: synthetic ? "Exercises calibration display only" : "Lower than 0.25 beats no-skill calibration",
      tone: s.latestBrierScore < 0.25 ? "positive" : "negative",
    },
  ];
  byId("metricGrid").innerHTML = metrics
    .map(
      (m) => `
        <article class="metric">
          <span class="label">${escapeHtml(m.label)}</span>
          <span class="metric-value ${m.tone}">${escapeHtml(m.value)}</span>
          <span class="metric-detail">${escapeHtml(m.detail)}</span>
        </article>
      `,
    )
    .join("");
}

function chartPath(points) {
  return points.map((point, index) => `${index ? "L" : "M"}${point.x},${point.y}`).join(" ");
}

function renderLineChart(rows) {
  const container = byId("capitalChart");
  if (!rows.length) {
    container.innerHTML = `<div class="empty">No completed performance rows yet.</div>`;
    return;
  }
  const width = 760;
  const height = 210;
  const pad = { top: 24, right: 24, bottom: 42, left: 58 };
  const values = rows.flatMap((row) => [row.capitalAfter, dashboardData.startingCapitalGbp + row.afterApiCostPnl]);
  values.push(dashboardData.startingCapitalGbp);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const x = (index) => pad.left + (index / Math.max(rows.length - 1, 1)) * (width - pad.left - pad.right);
  const y = (value) => pad.top + ((max - value) / span) * (height - pad.top - pad.bottom);
  const capital = rows.map((row, index) => ({ x: x(index), y: y(row.capitalAfter) }));
  const afterCost = rows.map((row, index) => ({
    x: x(index),
    y: y(dashboardData.startingCapitalGbp + row.afterApiCostPnl),
  }));
  const zeroY = y(dashboardData.startingCapitalGbp);
  const labels = rows.map((row, index) => {
    const tx = x(index);
    return `<text class="axis-label" x="${tx}" y="${height - 12}" text-anchor="middle">${escapeHtml(row.date.slice(5))}</text>`;
  });
  container.innerHTML = `
    <svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none">
      <line x1="${pad.left}" y1="${zeroY}" x2="${width - pad.right}" y2="${zeroY}" stroke="#b8c3c0" stroke-dasharray="5 6" />
      <text class="axis-label" x="10" y="${zeroY + 4}">${currency.format(dashboardData.startingCapitalGbp)}</text>
      <path d="${chartPath(capital)}" fill="none" stroke="#16806f" stroke-width="4" vector-effect="non-scaling-stroke" />
      <path d="${chartPath(afterCost)}" fill="none" stroke="#b56a13" stroke-width="3" vector-effect="non-scaling-stroke" />
      ${capital
        .map((point, index) => `<circle cx="${point.x}" cy="${point.y}" r="5" fill="#16806f"><title>${rows[index].date}: ${currency.format(rows[index].capitalAfter)}</title></circle>`)
        .join("")}
      ${labels.join("")}
    </svg>
  `;
}

function renderDailyBars(rows) {
  const container = byId("dailyBars");
  if (!rows.length) {
    container.innerHTML = `<div class="empty">No daily P/L rows yet.</div>`;
    return;
  }
  const max = Math.max(...rows.map((row) => Math.abs(row.dailyPnl)), 0.01);
  container.innerHTML = rows
    .map((row) => {
      const width = Math.max(3, (Math.abs(row.dailyPnl) / max) * 50);
      const gain = row.dailyPnl >= 0;
      return `
        <div class="bar-row">
          <div class="bar-row-top">
            <strong>${escapeHtml(row.date)}</strong>
            <span class="${signedClass(row.dailyPnl)}">${formatSignedCurrency(row.dailyPnl)}</span>
          </div>
          <div class="track" aria-label="${escapeHtml(row.date)} P/L ${formatSignedCurrency(row.dailyPnl)}">
            <span class="bar ${gain ? "gain" : "loss"}" style="width:${width}%"></span>
          </div>
          <span class="muted">${dashboardData.showcase?.synthetic_data_only ? "Synthetic benchmark" : "SPY benchmark"} ${formatSignedCurrency(row.spyBenchmarkPnl)} · Excess ${formatSignedCurrency(row.excessVsSpy)}</span>
        </div>
      `;
    })
    .join("");
}

function quoteMarkup(quote = {}) {
  const change = quote.changePct ?? null;
  return `
    <div class="quote-grid">
      <div class="quote-cell">
        <span class="label">Price</span>
        <span class="value">${quote.price ? `$${number.format(quote.price)}` : "n/a"}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Vs previous</span>
        <span class="value ${signedClass(Number(change) || 0)}">${change === null ? "n/a" : formatSignedPct(change)}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Provider</span>
        <span class="value">${escapeHtml(quote.provider || "n/a")}</span>
      </div>
    </div>
    <p class="muted">${escapeHtml(quote.freshness || "")}${quote.marketDate ? ` · ${escapeHtml(quote.marketDate)}` : ""}</p>
  `;
}

function renderPositions(positions) {
  const container = byId("positions");
  if (!positions.length) {
    container.innerHTML = `<div class="empty">No HOLD or REDUCE shadow positions in the latest review.</div>`;
    return;
  }
  container.innerHTML = positions
    .map(
      (position) => `
        <article class="position-card" data-symbol="${escapeHtml(position.symbol)}">
          <div class="position-top">
            <h3>${escapeHtml(position.symbol)}</h3>
            <span class="pill ${String(position.action).toLowerCase()}">${escapeHtml(position.action)}</span>
          </div>
          ${quoteMarkup(position.quote)}
          <p class="body-copy">${escapeHtml(position.rationale)}</p>
          <p class="body-copy"><strong>Next trigger:</strong> ${escapeHtml(position.nextReviewTrigger)}</p>
        </article>
      `,
    )
    .join("");
}

function renderForecastTable(forecasts) {
  const container = byId("forecastTable");
  if (!forecasts.length) {
    container.innerHTML = `<div class="empty">No forecasts recorded yet.</div>`;
    return;
  }
  container.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>Symbol</th>
          <th>Direction</th>
          <th>Confidence</th>
          <th>Allocated</th>
          <th>Horizon</th>
        </tr>
      </thead>
      <tbody>
        ${forecasts
          .map((f) => {
            const allocationLabel = f.allocated
              ? `${currency.format(f.notionalGbp || 0)} · ${formatPlainPct(f.allocationPct)}`
              : "Cash";
            const allocationNote = f.learningProbe
              ? "Learning probe"
              : f.allocationOverrideReason || f.allocationBlockReason || f.standardAllocationBlockReason || "";
            return `
              <tr>
                <td><strong>${escapeHtml(f.symbol)}</strong><br><span class="muted">${escapeHtml(f.sector || "")}</span></td>
                <td>${escapeHtml(f.direction)}</td>
                <td>${pct.format(f.confidencePct)}%</td>
                <td>${escapeHtml(allocationLabel)}${allocationNote ? `<br><span class="muted">${escapeHtml(allocationNote)}</span>` : ""}</td>
                <td>${escapeHtml(f.intendedHoldingDays || 1)}d</td>
              </tr>
            `;
          })
          .join("")}
      </tbody>
    </table>
  `;
}

function renderLearnings(learnings) {
  const timeline = byId("learningTimeline");
  if (!learnings.timeline.length) {
    const gate = learnings.promotionGate || {};
    timeline.innerHTML = `
      <div class="empty">
        No review hypotheses have been logged yet. Promoted strategy learnings are gated until
        ${escapeHtml(gate.minimumSessions || 20)} completed sessions.
      </div>
    `;
  } else {
    timeline.innerHTML = learnings.timeline
      .map(
        (item) => `
          <article class="timeline-item">
            <span class="label">${escapeHtml(item.date)} · ${escapeHtml(item.status || "")}</span>
            <h3>${escapeHtml(item.title)}</h3>
            <p class="body-copy">${escapeHtml(item.learning)}</p>
            ${item.why ? `<p class="body-copy muted">${escapeHtml(item.why)}</p>` : ""}
          </article>
        `,
      )
      .join("");
  }

  byId("stateBlocks").innerHTML = learnings.stateBlocks
    .map((block) => {
      const entries = block.entries.length
        ? block.entries
            .map((entry) => {
              const hitRate = entry.hitRate > 1 ? entry.hitRate : entry.hitRate * 100;
              return `
                <div class="state-entry">
                  <strong>${escapeHtml(entry.name)}</strong>
                  <div class="mini-track"><span class="mini-fill" style="width:${Math.max(0, Math.min(100, hitRate))}%"></span></div>
                  <span>${pct.format(hitRate)}%</span>
                </div>
              `;
            })
            .join("")
        : `<p class="body-copy muted">Waiting for more observations.</p>`;
      return `
        <article class="state-block">
          <h3>${escapeHtml(block.name)}</h3>
          ${entries}
        </article>
      `;
    })
    .join("");
}

function prettifyBucket(value) {
  return String(value || "unclassified")
    .replaceAll("_", " ")
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

function renderDecisionQuality(decisionQuality = {}) {
  const container = byId("decisionQuality");
  const buckets = decisionQuality.buckets || [];
  const details = decisionQuality.details || [];
  if (!buckets.length) {
    container.innerHTML = `<div class="empty">Decision-quality buckets will appear after reviewed outcomes are logged.</div>`;
    return;
  }
  const max = Math.max(...buckets.map((bucket) => bucket.count), 1);
  container.innerHTML = `
    <div class="bucket-list">
      ${buckets
        .map(
          (bucket) => `
            <div class="bucket-row">
              <div class="bar-row-top">
                <strong>${escapeHtml(prettifyBucket(bucket.name))}</strong>
                <span>${escapeHtml(bucket.count)}</span>
              </div>
              <div class="mini-track"><span class="mini-fill" style="width:${(bucket.count / max) * 100}%"></span></div>
            </div>
          `,
        )
        .join("")}
    </div>
    <div class="quality-details">
      ${details
        .slice(0, 6)
        .map(
          (detail) => `
            <article class="compact-card">
              <div class="position-top">
                <strong>${escapeHtml(detail.date)} · ${escapeHtml(detail.symbol)}</strong>
                <span class="pill ${detail.hit ? "ok" : "fetch_failed"}">${detail.hit ? "hit" : "miss"}</span>
              </div>
              <span class="label">${escapeHtml(prettifyBucket(detail.bucket))} · ${escapeHtml(detail.direction || "")} · ${formatSignedPct(detail.returnPct || 0)}</span>
              ${detail.summary ? `<p class="body-copy">${escapeHtml(detail.summary)}</p>` : ""}
            </article>
          `,
        )
        .join("")}
    </div>
  `;
}

function renderCalibration(learnings = {}) {
  const container = byId("calibrationChart");
  const rows = learnings.calibration || [];
  if (!rows.length) {
    container.innerHTML = `<div class="empty">Calibration buckets need more forecasts.</div>`;
    return;
  }
  container.innerHTML = rows
    .map((row) => {
      const confidenceMid = Number(row.bucket.split("-")[0] || 0) + 2;
      const hitRate = Number(row.hitRate) || 0;
      return `
        <div class="calibration-row">
          <div class="bar-row-top">
            <strong>${escapeHtml(row.bucket)}%</strong>
            <span>${pct.format(hitRate)}% hit · ${escapeHtml(row.forecasts)} obs</span>
          </div>
          <div class="comparison-bars">
            <span class="comparison-bar expected" style="width:${Math.min(100, confidenceMid)}%"></span>
            <span class="comparison-bar actual" style="width:${Math.max(2, Math.min(100, hitRate))}%"></span>
          </div>
          <span class="muted">Expected around ${pct.format(confidenceMid)}%; Brier ${number.format(row.meanBrier || 0)}</span>
        </div>
      `;
    })
    .join("");
}

function renderHoldingTheses(theses = []) {
  const container = byId("holdingTheses");
  if (!theses.length) {
    container.innerHTML = `<div class="empty">No shadow thesis lifecycle records yet.</div>`;
    return;
  }
  container.innerHTML = theses
    .map(
      (thesis) => `
        <article class="holding-card">
          <div class="position-top">
            <div>
              <h3>${escapeHtml(thesis.symbol)} · ${escapeHtml(thesis.direction || "")}</h3>
              <span class="source-meta">${escapeHtml(thesis.sector || "")} · opened ${escapeHtml(thesis.openedDate || "n/a")}</span>
            </div>
            <span class="pill ${String(thesis.action).toLowerCase()}">${escapeHtml(thesis.action)}</span>
          </div>
          <div class="quote-grid">
            <div class="quote-cell">
              <span class="label">Elapsed</span>
              <span class="value">${escapeHtml(thesis.daysElapsed ?? "n/a")}d</span>
            </div>
            <div class="quote-cell">
              <span class="label">Remaining</span>
              <span class="value">${escapeHtml(thesis.daysRemaining ?? "n/a")}d</span>
            </div>
            <div class="quote-cell">
              <span class="label">Latest move</span>
              <span class="value ${signedClass(Number(thesis.quote?.changePct) || 0)}">${thesis.quote?.changePct == null ? "n/a" : formatSignedPct(thesis.quote.changePct)}</span>
            </div>
          </div>
          <div
            class="price-chart"
            data-price-chart
            data-symbol="${escapeHtml(thesis.symbol)}"
            data-from="${escapeHtml(thesis.openedDate || thesis.latestReviewDate || "")}"
            data-to="${escapeHtml(thesis.latestReviewDate || thesis.openedDate || "")}"
          >
            <div class="empty">Loading price chart...</div>
          </div>
          <p class="body-copy"><strong>Thesis:</strong> ${escapeHtml(thesis.thesis)}</p>
          <p class="body-copy"><strong>Invalidation:</strong> ${escapeHtml(thesis.invalidation)}</p>
          <p class="body-copy muted">${escapeHtml(thesis.latestRationale)}</p>
        </article>
      `,
    )
    .join("");
  if (document.querySelector('[data-tab-panel="positions"].active')) {
    loadPriceCharts();
  }
}

function renderPriceChart(container, history) {
  container.dataset.loaded = "1";
  const points = history.points || [];
  if (points.length < 2) {
    container.innerHTML = `<div class="empty">Not enough price history for ${escapeHtml(history.symbol || "this symbol")}.</div>`;
    return;
  }
  const width = 520;
  const height = 168;
  const pad = { top: 16, right: 16, bottom: 28, left: 44 };
  const prices = points.map((point) => Number(point.price)).filter((value) => Number.isFinite(value));
  const min = Math.min(...prices);
  const max = Math.max(...prices);
  const span = max - min || 1;
  const x = (index) => pad.left + (index / Math.max(points.length - 1, 1)) * (width - pad.left - pad.right);
  const y = (price) => pad.top + ((max - price) / span) * (height - pad.top - pad.bottom);
  const chartPoints = points.map((point, index) => ({ x: x(index), y: y(Number(point.price)), point }));
  const start = Number(points[0].price);
  const end = Number(points[points.length - 1].price);
  const movePct = start ? ((end - start) / start) * 100 : 0;
  container.innerHTML = `
    <div class="price-chart-top">
      <div>
        <span class="label">Logged price path</span>
        <strong class="${signedClass(movePct)}">${formatSignedPct(movePct)}</strong>
      </div>
      <span class="source-meta">${escapeHtml(history.provider || "")} · ${escapeHtml(history.resolution || "")}</span>
    </div>
    <svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" role="img" aria-label="${escapeHtml(history.symbol)} price history">
      <line x1="${pad.left}" y1="${y(start)}" x2="${width - pad.right}" y2="${y(start)}" stroke="#b8c3c0" stroke-dasharray="4 5" />
      <path d="${chartPath(chartPoints)}" fill="none" stroke="${movePct >= 0 ? "#287d45" : "#bf3f3f"}" stroke-width="3" vector-effect="non-scaling-stroke" />
      ${chartPoints
        .filter((_, index) => index === 0 || index === chartPoints.length - 1)
        .map(({ x: cx, y: cy, point }) => `<circle cx="${cx}" cy="${cy}" r="4" fill="#18201f"><title>${escapeHtml(point.label || point.timestamp)}: $${number.format(point.price)}</title></circle>`)
        .join("")}
      <text class="axis-label" x="6" y="${y(max) + 4}">$${number.format(max)}</text>
      <text class="axis-label" x="6" y="${y(min) + 4}">$${number.format(min)}</text>
      <text class="axis-label" x="${pad.left}" y="${height - 8}" text-anchor="start">${escapeHtml(points[0].label || "")}</text>
      <text class="axis-label" x="${width - pad.right}" y="${height - 8}" text-anchor="end">${escapeHtml(points[points.length - 1].label || "")}</text>
    </svg>
  `;
}

async function loadPriceCharts() {
  const charts = Array.from(document.querySelectorAll("[data-price-chart]"));
  await Promise.all(
    charts.map(async (container) => {
      if (container.dataset.loaded === "1" || container.dataset.loading === "1") {
        return;
      }
      container.dataset.loading = "1";
      const symbol = container.dataset.symbol;
      const from = container.dataset.from;
      const to = container.dataset.to || from;
      if (!symbol || !from) {
        container.innerHTML = `<div class="empty">No position date available for a chart.</div>`;
        container.dataset.loaded = "1";
        delete container.dataset.loading;
        return;
      }
      try {
        const params = new URLSearchParams({ symbol, from, to });
        const response = await fetch(apiUrl(`/api/price-history?${params.toString()}`), { cache: "no-store" });
        if (!response.ok) throw new Error(`Price history failed: ${response.status}`);
        renderPriceChart(container, await response.json());
      } catch (error) {
        container.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
      } finally {
        delete container.dataset.loading;
      }
    }),
  );
}

function renderCostEdge(costEdge = {}) {
  const container = byId("costEdge");
  const summary = costEdge.summary || {};
  const series = costEdge.series || [];
  container.innerHTML = `
    <div class="quote-grid">
      <div class="quote-cell">
        <span class="label">Trading P/L</span>
        <span class="value ${signedClass(summary.cumulativeTradingPnl || 0)}">${formatSignedCurrency(summary.cumulativeTradingPnl || 0)}</span>
      </div>
      <div class="quote-cell">
        <span class="label">AI cost</span>
        <span class="value negative">${currency.format(summary.cumulativeApiCost || 0)}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Net after cost</span>
        <span class="value ${signedClass(summary.netAfterApiCost || 0)}">${formatSignedCurrency(summary.netAfterApiCost || 0)}</span>
      </div>
    </div>
    <p class="body-copy">${escapeHtml(summary.coveredDays || 0)} of ${escapeHtml(summary.totalDays || 0)} days covered the estimated AI operating cost.</p>
    <div class="cost-days">
      ${series
        .slice()
        .reverse()
        .map(
          (row) => `
            <div class="cost-day">
              <strong>${escapeHtml(row.date)}</strong>
              <span class="${signedClass(row.dailyTradingPnl)}">${formatSignedCurrency(row.dailyTradingPnl)}</span>
              <span class="muted">cost ${currency.format(row.dailyApiCost)}</span>
            </div>
          `,
        )
        .join("")}
    </div>
  `;
}

function renderBenchmarkDiagnostics(benchmark = {}) {
  const container = byId("benchmarkDiagnostics");
  const summary = benchmark.summary || {};
  const days = benchmark.days || [];
  const synthetic = dashboardData?.showcase?.synthetic_data_only === true;
  container.innerHTML = `
    <div class="quote-grid">
      <div class="quote-cell">
        <span class="label">${synthetic ? "Vs fixture benchmark" : "Vs SPY"}</span>
        <span class="value ${signedClass((summary.tradingPnl || 0) - (summary.spyPnl || 0))}">${formatSignedCurrency((summary.tradingPnl || 0) - (summary.spyPnl || 0))}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Vs equal-weight</span>
        <span class="value ${signedClass(summary.sizingAlpha || 0)}">${formatSignedCurrency(summary.sizingAlpha || 0)}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Cost covered</span>
        <span class="value">${escapeHtml(summary.coveredApiCostDays || 0)}/${escapeHtml(summary.days || 0)}</span>
      </div>
    </div>
    <div class="diagnostic-list">
      ${days
        .slice()
        .reverse()
        .map(
          (day) => `
            <article class="diagnostic-row">
              <div class="position-top">
                <div>
                  <strong>${escapeHtml(day.date)}</strong>
                  <p class="muted">Invested ${formatPlainPct(day.investedPct)} · cash ${currency.format(day.cashGbp || 0)}</p>
                </div>
                <div class="diagnostic-badges">
                  <span class="pill ${day.beatSpy ? "ok" : "fetch_failed"}">${synthetic ? (day.beatSpy ? "beat fixture" : "lagged fixture") : (day.beatSpy ? "beat SPY" : "lagged SPY")}</span>
                  <span class="pill ${day.beatEqualWeight ? "ok" : "fetch_failed"}">${day.beatEqualWeight ? "beat equal" : "sizing drag"}</span>
                  <span class="pill ${day.coveredApiCost ? "ok" : "fetch_failed"}">${day.coveredApiCost ? "covered cost" : "cost drag"}</span>
                </div>
              </div>
              <div class="quote-grid compact">
                <div class="quote-cell"><span class="label">Trading</span><span class="value ${signedClass(day.tradingPnl || 0)}">${formatSignedCurrency(day.tradingPnl || 0)}</span></div>
                <div class="quote-cell"><span class="label">${synthetic ? "Fixture" : "SPY"}</span><span class="value ${signedClass(day.spyPnl || 0)}">${formatSignedCurrency(day.spyPnl || 0)}</span></div>
                <div class="quote-cell"><span class="label">Equal</span><span class="value ${signedClass(day.equalWeightPnl || 0)}">${formatSignedCurrency(day.equalWeightPnl || 0)}</span></div>
              </div>
            </article>
          `,
        )
        .join("")}
    </div>
  `;
}

function renderManagedPortfolio(managed = {}) {
  const container = byId("managedPortfolio");
  const state = managed.state || {};
  const positions = managed.openPositions || [];
  const events = managed.events || {};
  container.innerHTML = `
    <div class="quote-grid">
      <div class="quote-cell"><span class="label">Equity</span><span class="value ${signedClass((state.equityGbp || 100) - dashboardData.startingCapitalGbp)}">${currency.format(state.equityGbp || 0)}</span></div>
      <div class="quote-cell"><span class="label">Realised</span><span class="value ${signedClass(state.realizedPnlGbp || 0)}">${formatSignedCurrency(state.realizedPnlGbp || 0)}</span></div>
      <div class="quote-cell"><span class="label">Unrealised</span><span class="value ${signedClass(state.unrealizedPnlGbp || 0)}">${formatSignedCurrency(state.unrealizedPnlGbp || 0)}</span></div>
    </div>
    <p class="body-copy">${escapeHtml(state.openPositions || 0)} open positions · cash ${currency.format(state.cashGbp || 0)} · updated ${escapeHtml(state.lastMarketDate || "n/a")}</p>
    <div class="managed-position-list">
      ${positions.length
        ? positions
            .map(
              (position) => `
                <article class="compact-card">
                  <div class="position-top">
                    <strong>${escapeHtml(position.symbol)} · ${escapeHtml(position.direction || "")}</strong>
                    <span class="pill ${String(position.latestAction || "").toLowerCase()}">${escapeHtml(position.latestAction || "OPEN")}</span>
                  </div>
                  <span class="${signedClass(position.unrealizedPnlGbp || 0)}">${formatSignedCurrency(position.unrealizedPnlGbp || 0)} unrealised · ${formatSignedPct(position.signedReturnPct || 0)}</span>
                  <p class="body-copy">${escapeHtml(position.thesis || "")}</p>
                </article>
              `,
            )
            .join("")
        : `<div class="empty">No open managed positions.</div>`}
    </div>
    <p class="muted">Events: OPEN ${escapeHtml((events.counts || {}).OPEN || 0)} · HOLD ${escapeHtml((events.counts || {}).HOLD || 0)} · REDUCE ${escapeHtml((events.counts || {}).REDUCE || 0)} · CLOSE ${escapeHtml((events.counts || {}).CLOSE || 0)}</p>
  `;
}

function renderWatchlistImpact(watchlist = {}) {
  const container = byId("watchlistImpact");
  const summary = watchlist.summary || {};
  const days = watchlist.days || [];
  if (!days.length) {
    container.innerHTML = `<div class="empty">Watchlist discovery is enabled, but no reviewed watchlist forecasts have landed yet.</div>`;
    return;
  }
  container.innerHTML = `
    <div class="quote-grid">
      <div class="quote-cell"><span class="label">Forecasts</span><span class="value">${escapeHtml(summary.forecasts || 0)}</span></div>
      <div class="quote-cell"><span class="label">Hit rate</span><span class="value">${formatRate(summary.hitRate)}</span></div>
      <div class="quote-cell"><span class="label">Would-have P/L</span><span class="value ${signedClass(summary.wouldHavePnlGbp || 0)}">${formatSignedCurrency(summary.wouldHavePnlGbp || 0)}</span></div>
    </div>
    <div class="watchlist-days">
      ${days
        .slice()
        .reverse()
        .map(
          (day) => `
            <article class="compact-card">
              <div class="position-top">
                <strong>${escapeHtml(day.date)}</strong>
                <span class="pill">${day.allocationsAllowed ? "allocatable" : "observe-only"}</span>
              </div>
              <p class="muted">Active: ${(day.activeSymbols || []).map(escapeHtml).join(", ") || "none"}</p>
              ${(day.outcomes || [])
                .map(
                  (outcome) => `
                    <div class="bar-row-top">
                      <span>${escapeHtml(outcome.symbol)} ${escapeHtml(outcome.direction || "")} · ${outcome.hit ? "hit" : "miss"}</span>
                      <span class="${signedClass(outcome.wouldHavePnlGbp || 0)}">${formatSignedCurrency(outcome.wouldHavePnlGbp || 0)}</span>
                    </div>
                  `,
                )
                .join("") || `<p class="body-copy muted">No watchlist name made the reviewed five forecasts.</p>`}
            </article>
          `,
        )
        .join("")}
    </div>
  `;
}

function renderReadinessScore(readiness = {}) {
  const container = byId("readinessScore");
  const checks = readiness.checks || [];
  container.innerHTML = `
    <div class="readiness-score ${readiness.status || "not_ready"}">
      <strong>${escapeHtml(readiness.scorePct || 0)}%</strong>
      <span>${escapeHtml((readiness.status || "not_ready").replaceAll("_", " "))}</span>
      <p>${escapeHtml(readiness.completedSessions || 0)}/${escapeHtml(readiness.targetSessions || 0)} sessions toward first verdict</p>
    </div>
    <div class="readiness-checks">
      ${checks
        .map(
          (check) => `
            <div class="readiness-check">
              <span class="pill ${check.passed ? "ok" : "fetch_failed"}">${check.passed ? "pass" : "wait"}</span>
              <div>
                <strong>${escapeHtml(check.name)}</strong>
                <p class="muted">${escapeHtml(check.detail || "")}</p>
              </div>
            </div>
          `,
        )
        .join("")}
    </div>
  `;
}

function renderSourceUsefulness(sourceUsefulness = {}, synthetic = false) {
  const container = byId("sourceUsefulness");
  const sources = sourceUsefulness.sources || [];
  const summary = sourceUsefulness.summary || {};
  if (!sources.length) {
    container.innerHTML = `<div class="empty">${synthetic
      ? "Synthetic fixtures intentionally omit fetched articles and citations; source evaluation remains visible in the implementation and tests."
      : "Cited source usefulness will appear after forecasts and reviews cite sources."}</div>`;
    return;
  }
  container.innerHTML = `
    <div class="quote-grid">
      <div class="quote-cell"><span class="label">Uses</span><span class="value">${escapeHtml(summary.totalUses || 0)}</span></div>
      <div class="quote-cell"><span class="label">Helpful</span><span class="value positive">${escapeHtml(summary.helped || 0)}</span></div>
      <div class="quote-cell"><span class="label">Hurt</span><span class="value negative">${escapeHtml(summary.hurt || 0)}</span></div>
    </div>
    <div class="source-score-list">
      ${sources
        .slice(0, 8)
        .map(
          (source) => `
            <article class="compact-card">
              <div class="source-card-top">
                <div>
                  <h3>${externalLink(source.url, source.title)}</h3>
                  <span class="source-meta">${escapeHtml(source.publisher || "")} · last used ${escapeHtml(source.lastUsedDate || "n/a")}</span>
                </div>
                <span class="pill">${escapeHtml(source.uses)} uses</span>
              </div>
              <span class="source-meta">helped ${escapeHtml(source.helped)} · hurt ${escapeHtml(source.hurt)} · neutral ${escapeHtml(source.neutral)}</span>
              <p class="body-copy">${escapeHtml((source.usedFor || []).join(" · "))}</p>
            </article>
          `,
        )
        .join("")}
    </div>
  `;
}

function renderDataQuality(dataQuality = {}) {
  const feeds = dataQuality.sourceFeeds || {};
  const providers = dataQuality.providers || {};
  byId("dataQuality").innerHTML = `
    <div class="quality-tile-grid">
      <div class="quote-cell">
        <span class="label">Coverage</span>
        <span class="value">${pct.format(dataQuality.latestCoveragePct || 0)}%</span>
      </div>
      <div class="quote-cell">
        <span class="label">Quotes cached</span>
        <span class="value">${escapeHtml(dataQuality.quoteSymbols || 0)}/${escapeHtml(dataQuality.expectedUniverse || 0)}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Quote date</span>
        <span class="value">${escapeHtml(dataQuality.latestQuoteMarketDate || "n/a")}</span>
      </div>
      <div class="quote-cell">
        <span class="label">${dataQuality.synthetic ? "Source mode" : "Source feeds"}</span>
        <span class="value">${dataQuality.synthetic ? "Offline" : `${escapeHtml(feeds.ok || 0)} ok`}</span>
      </div>
    </div>
    <div class="status-list">
      <p class="body-copy"><strong>Historical:</strong> ${escapeHtml(providers.historical_daily || "n/a")}</p>
      <p class="body-copy"><strong>Quotes/calendar:</strong> ${escapeHtml(providers.current_quotes_and_calendar || "n/a")}</p>
      ${dataQuality.synthetic
        ? `<p class="body-copy"><strong>Adapter status:</strong> Provider and RSS adapters are present in code but are not used by the bundled offline fixtures.</p>`
        : `<p class="body-copy"><strong>Alpha Vantage calls:</strong> ${escapeHtml(dataQuality.alphaVantageBudget || "n/a")} budgeted of ${escapeHtml(dataQuality.alphaVantageLimit || "n/a")} free daily limit.</p>
           <p class="body-copy"><strong>Finnhub board:</strong> ${escapeHtml(dataQuality.finnhubQuoteBudget || "n/a")} quote budget · ${escapeHtml(dataQuality.finnhubCandleBudget || "n/a")} daily-candle budget.</p>
           <p class="body-copy"><strong>RSS status:</strong> ${escapeHtml(feeds.failed || 0)} failed · ${escapeHtml(feeds.noRss || 0)} without RSS configured.</p>`}
    </div>
  `;
}

function renderCandidateBoard(candidateBoard = {}) {
  const container = byId("candidateBoard");
  if (!candidateBoard.enabled) {
    container.innerHTML = `<div class="empty">No candidate board has been recorded yet.</div>`;
    return;
  }
  const summary = candidateBoard.summary || {};
  const configured = candidateBoard.configured || {};
  const rows = candidateBoard.topCandidates || [];
  const alphaSymbols = candidateBoard.alphaVantageSymbols || [];
  const requestedFinnhubSymbols = candidateBoard.finnhubExpandedRequestedSymbols || [];
  const finnhubSymbols = candidateBoard.finnhubExpandedSymbols || [];
  container.innerHTML = `
    <div class="quality-tile-grid">
      <div class="quote-cell">
        <span class="label">Configured board</span>
        <span class="value">${escapeHtml(configured.total || 0)}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Latest recorded</span>
        <span class="value">${escapeHtml(summary.total || 0)}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Alpha watchlist</span>
        <span class="value">${escapeHtml(summary.alphaWatchlist || 0)}/${escapeHtml(configured.alphaWatchlist || 0)}</span>
      </div>
      <div class="quote-cell">
        <span class="label">Finnhub expanded</span>
        <span class="value">${escapeHtml(summary.finnhubExpanded || 0)}/${escapeHtml(configured.finnhubExpanded || 0)}</span>
      </div>
    </div>
    <div class="symbol-strip">
      <span class="label">Alpha Vantage watchlist</span>
      <p>${alphaSymbols.length ? alphaSymbols.map((symbol) => `<span class="pill alpha">${escapeHtml(symbol)}</span>`).join("") : "n/a"}</p>
    </div>
    <div class="symbol-strip">
      <span class="label">Finnhub requested</span>
      <p>${requestedFinnhubSymbols.length ? requestedFinnhubSymbols.map((symbol) => `<span class="pill finnhub">${escapeHtml(symbol)}</span>`).join("") : "n/a"}</p>
    </div>
    <div class="symbol-strip">
      <span class="label">Finnhub active</span>
      <p>${finnhubSymbols.length ? finnhubSymbols.map((symbol) => `<span class="pill finnhub">${escapeHtml(symbol)}</span>`).join("") : "n/a"}</p>
    </div>
    <div class="table-wrap candidate-table">
      <table>
        <thead>
          <tr>
            <th>Rank</th>
            <th>Symbol</th>
            <th>Tier</th>
            <th>Bias</th>
            <th>Score</th>
            <th>History</th>
          </tr>
        </thead>
        <tbody>
          ${rows
            .slice(0, 12)
            .map(
              (row, index) => `
                <tr>
                  <td>${index + 1}</td>
                  <td><strong>${escapeHtml(row.symbol)}</strong><br><span class="muted">${escapeHtml(row.sector || "")}</span></td>
                  <td><span class="pill ${row.tier === "Finnhub expanded" ? "finnhub" : row.tier === "Alpha watchlist" ? "alpha" : "core"}">${escapeHtml(row.tier)}</span></td>
                  <td>${escapeHtml(row.preferredDirection || "")}<br><span class="muted">${escapeHtml(row.agreement || row.bias || "")}</span></td>
                  <td>${number.format(row.score || 0)}</td>
                  <td>${escapeHtml(row.provider || "n/a")}<br><span class="muted">AV ${escapeHtml(row.alphaVantageSessions || 0)} · FH ${escapeHtml(row.finnhubSessions || 0)}</span></td>
                </tr>
              `,
            )
            .join("")}
        </tbody>
      </table>
    </div>
    <p class="body-copy muted">Configured board is ${escapeHtml(configured.core || 0)} core + ${escapeHtml(configured.alphaWatchlist || 0)} Alpha Vantage watchlist + ${escapeHtml(configured.finnhubExpanded || 0)} Finnhub-expanded names. Requested Finnhub names are only sent to the AI when quote and daily-candle history both hydrate. Finnhub-expanded rows can be forecast and scored, but allocation remains blocked until provider-quality rules are deliberately relaxed.</p>
  `;
}

function formatDateTime(value) {
  if (!value) return "Unknown time";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

function renderSourceUpdates(sourceUpdates = {}, synthetic = false) {
  byId("sourceUpdatedAt").textContent = synthetic
    ? "Offline fixture mode"
    : sourceUpdates.generatedAt
      ? `Checked ${formatDateTime(sourceUpdates.generatedAt)}`
      : "Not checked yet";

  const latest = sourceUpdates.latestArticles || [];
  byId("latestSourcePosts").innerHTML = latest.length
    ? latest
        .slice(0, 6)
        .map(
          (article) => `
            <article class="source-post">
              <div class="source-post-top">
                <span class="label">${escapeHtml(article.sourceName)}</span>
                <span class="source-meta">${escapeHtml(formatDateTime(article.publishedAt))}</span>
              </div>
              <h3>${externalLink(article.url, article.title || "Untitled post")}</h3>
              ${article.summary ? `<p class="body-copy">${escapeHtml(article.summary)}</p>` : ""}
            </article>
          `,
        )
        .join("")
    : `<div class="empty">${synthetic
      ? "Network fetching is disabled in this public showcase; no live posts are bundled."
      : "No fetched posts yet. Use Refresh posts to pull current RSS updates."}</div>`;

  const sources = sourceUpdates.sources || [];
  byId("sourceCards").innerHTML = sources
    .map((source) => {
      const articles = (source.articles || []).slice(0, 3);
      const articleList = articles.length
        ? `<ul>${articles
            .map(
              (article) => `
                <li>
                  ${externalLink(article.url, article.title || "Untitled post")}
                  <span class="source-meta"> · ${escapeHtml(formatDateTime(article.publishedAt))}</span>
                </li>
              `,
            )
            .join("")}</ul>`
        : `<p class="body-copy muted">${synthetic
          ? "Reference configuration only; no network request is made."
          : source.rss ? "No posts fetched yet." : "No RSS feed configured."}</p>`;
      const sourceStatus = synthetic ? "fixture" : (source.status || "ready");
      return `
        <article class="source-card">
          <div class="source-card-top">
            <div>
              <h3>${externalLink(source.url, source.name)}</h3>
              <span class="source-meta">${escapeHtml(source.sourceType || "")}</span>
            </div>
            <span class="pill ${escapeHtml(sourceStatus)}">${escapeHtml(sourceStatus).replaceAll("_", " ")}</span>
          </div>
          <p class="body-copy">${escapeHtml((source.bestFor || []).join(" · "))}</p>
          ${articleList}
          ${source.error ? `<p class="body-copy negative">${escapeHtml(source.error)}</p>` : ""}
        </article>
      `;
    })
    .join("");
}

function renderDayCards(days) {
  const container = byId("dayCards");
  if (!days.length) {
    container.innerHTML = `<div class="empty">No completed review days yet.</div>`;
    return;
  }
  container.innerHTML = days
    .slice()
    .reverse()
    .map((day) => {
      const p = day.portfolio || {};
      return `
        <article class="day-card">
          <div class="day-card-header">
            <div>
              <span class="label">${escapeHtml(day.sessionType || "")}</span>
              <h3>${escapeHtml(day.date)}</h3>
            </div>
            <strong class="${signedClass(Number(p.net_pnl_gbp) || 0)}">${formatSignedCurrency(Number(p.net_pnl_gbp) || 0)}</strong>
          </div>
          ${day.summary ? `<p class="body-copy">${escapeHtml(day.summary)}</p>` : ""}
          <div class="outcome-grid">
            ${day.outcomes
              .map(
                (o) => `
                  <div class="outcome">
                    <strong>${escapeHtml(o.symbol)}</strong>
                    <span class="label">${escapeHtml(o.direction)} · ${o.hit ? "hit" : "miss"}</span>
                    <span class="value ${signedClass(o.signedReturnPct)}">${formatSignedPct(o.signedReturnPct)}</span>
                  </div>
                `,
              )
              .join("")}
          </div>
        </article>
      `;
    })
    .join("");
}

function render(data) {
  dashboardData = data;
  const synthetic = data.showcase?.synthetic_data_only === true;
  byId("quoteButton").hidden = synthetic;
  byId("sourceRefreshButton").hidden = synthetic;
  byId("generatedAt").textContent = `Updated ${new Date(data.generatedAt).toLocaleString()}`;
  renderMetrics(data);
  renderLineChart(data.performance);
  renderDailyBars(data.performance);
  renderPositions(data.activeShadowPositions);
  renderForecastTable(data.latestForecasts);
  renderLearnings(data.learnings);
  renderDecisionQuality(data.decisionQuality);
  renderCalibration(data.learnings);
  renderHoldingTheses(data.holdingTheses);
  renderCostEdge(data.costEdge);
  renderBenchmarkDiagnostics(data.benchmarkDiagnostics);
  renderManagedPortfolio(data.managedPortfolio);
  renderWatchlistImpact(data.watchlistImpact);
  renderCandidateBoard(data.candidateBoard);
  renderReadinessScore(data.readinessScore);
  renderSourceUsefulness(data.sourceUsefulness, synthetic);
  renderDataQuality(data.dataQuality);
  renderSourceUpdates(data.sourceUpdates, synthetic);
  renderDayCards(data.dailyBreakdown);
}

async function loadDashboard() {
  const response = await fetch(apiUrl("/api/dashboard"), { cache: "no-store" });
  if (!response.ok) throw new Error(`Dashboard request failed: ${response.status}`);
  render(await response.json());
}

async function updateQuotes() {
  const button = byId("quoteButton");
  button.disabled = true;
  button.textContent = "Updating...";
  try {
    const response = await fetch(apiUrl("/api/live-quotes"), { cache: "no-store" });
    if (!response.ok) throw new Error(`Quote request failed: ${response.status}`);
    const payload = await response.json();
    const quoteBySymbol = new Map(payload.quotes.map((quote) => [quote.symbol, quote]));
    dashboardData.activeShadowPositions = dashboardData.activeShadowPositions.map((position) => ({
      ...position,
      quote: quoteBySymbol.get(position.symbol) || position.quote,
    }));
    renderPositions(dashboardData.activeShadowPositions);
  } finally {
    button.disabled = false;
    button.textContent = "Update quotes";
  }
}

async function refreshSourceUpdates() {
  const button = byId("sourceRefreshButton");
  button.disabled = true;
  button.textContent = "Refreshing...";
  try {
    const response = await fetch(apiUrl("/api/source-updates?refresh=1"), { cache: "no-store" });
    if (!response.ok) throw new Error(`Source update request failed: ${response.status}`);
    const payload = await response.json();
    dashboardData.sourceUpdates = payload;
    renderSourceUpdates(payload);
  } finally {
    button.disabled = false;
    button.textContent = "Refresh posts";
  }
}

byId("refreshButton").addEventListener("click", loadDashboard);
byId("quoteButton").addEventListener("click", updateQuotes);
byId("sourceRefreshButton").addEventListener("click", refreshSourceUpdates);
initTabs();
setInterval(() => {
  if (dashboardData?.showcase?.synthetic_data_only !== true) {
    refreshSourceUpdates().catch(() => {});
  }
}, 15 * 60 * 1000);

loadDashboard().catch((error) => {
  document.body.innerHTML = `<main><section class="panel"><h1>Dashboard failed to load</h1><p class="body-copy">${escapeHtml(error.message)}</p></section></main>`;
});
