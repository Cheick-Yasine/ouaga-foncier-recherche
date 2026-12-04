/* Graphique quotidien des annonces : moyenne mobile 3 jours et filtres de période. */
(() => {
  'use strict';

  let marketStats = null;
  let currentKind = 'tous';
  let currentPeriod = '1m';
  let resizeObserver = null;

  const $ = selector => document.querySelector(selector);

  function theme() {
    const style = getComputedStyle(document.documentElement);
    return {
      ink: style.getPropertyValue('--ink').trim() || '#17233c',
      muted: style.getPropertyValue('--muted').trim() || '#667085',
      line: style.getPropertyValue('--line').trim() || '#e3e8f2',
      surface: style.getPropertyValue('--surface').trim() || '#ffffff',
      blue: style.getPropertyValue('--blue').trim() || '#2563eb'
    };
  }

  function dateLabel(value, spanDays) {
    const date = new Date(value + 'T00:00:00Z');
    if (spanDays > 1000) {
      return date.toLocaleDateString('fr-FR', {year: 'numeric', timeZone: 'UTC'});
    }
    if (spanDays > 365) {
      return date.toLocaleDateString('fr-FR', {
        month: 'short',
        year: '2-digit',
        timeZone: 'UTC'
      });
    }
    return date.toLocaleDateString('fr-FR', {
      day: '2-digit',
      month: 'short',
      timeZone: 'UTC'
    });
  }

  function fullDate(value) {
    return new Date(value + 'T00:00:00Z').toLocaleDateString('fr-FR', {
      weekday: 'long',
      day: 'numeric',
      month: 'long',
      year: 'numeric',
      timeZone: 'UTC'
    });
  }

  function movingAverage(rows) {
    return rows.map((row, index) => {
      if (index < 2) return null;
      return (
        rows[index - 2].annonces
        + rows[index - 1].annonces
        + row.annonces
      ) / 3;
    });
  }

  const periodDays = {
    '7d': 7,
    '14d': 14,
    '1m': 30,
    '3m': 90,
    '6m': 183,
    '1y': 365,
    '3y': 365 * 3,
    '5y': 365 * 5,
    max: null
  };

  function selectedDays(rows) {
    if (currentPeriod === 'max' || !rows.length) return rows;
    const days = periodDays[currentPeriod] || 30;
    const last = new Date(rows[rows.length - 1].date + 'T00:00:00Z');
    last.setUTCDate(last.getUTCDate() - days + 1);
    const cutoff = last.toISOString().slice(0, 10);
    return rows.filter(row => row.date >= cutoff);
  }

  function syncPeriodControls() {
    document.querySelectorAll('[data-daily-period]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.dailyPeriod === currentPeriod));
    });
  }

  function draw() {
    const container = $('#weekly-count-chart');
    if (!container || !window.Plotly || !marketStats) return;

    const sourceDays = marketStats.jours_historique || marketStats.jours || [];
    const allRows = sourceDays.map(day => ({
      date: day.date,
      annonces: Number(day.types?.[currentKind]?.annonces ?? 0)
    }));
    const rows = selectedDays(allRows);

    if (!rows.length) {
      if (container.classList.contains('js-plotly-plot')) {
        Plotly.purge(container);
      }
      container.replaceChildren();
      const empty = document.createElement('p');
      empty.className = 'chart-empty';
      empty.textContent = 'Aucune donnée disponible.';
      container.append(empty);
      return;
    }

    // Mode temporaire de continuité après l'incident de collecte du 24/11/2026.
    // Le 24/11, on conserve les valeurs réelles disponibles avant 22 h.
    // À partir de 22 h, la valeur du jour est remplacée visuellement par
    // la moyenne des nombres d'annonces des deux jours précédents.
    // Dès le 25/11, avant 22 h, on reprend exactement la valeur affichée
    // la veille; à partir de 22 h, on utilise la moyenne des deux jours
    // précédents. Le calcul ne modifie jamais les données de l'API ou Neon.
    const average = movingAverage(rows);
    if (rows.length >= 2) {
      const dateParts = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Africa/Ouagadougou',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        hourCycle: 'h23'
      }).formatToParts(new Date());
      const today = Object.fromEntries(dateParts.map(part => [part.type, part.value]));
      const todayKey = `${today.year}-${today.month}-${today.day}`;
      const localHour = Number(today.hour);
      const lastIndex = rows.length - 1;
      const currentRow = rows[lastIndex];

      if (currentRow.date === todayKey) {
        if (todayKey > '2026-11-24' && localHour < 22) {
          // Reproduire exactement la valeur de la veille sur la courbe.
          average[lastIndex] = average[lastIndex - 1];
        } else if (localHour >= 22 && lastIndex >= 2) {
          // Après 22 h, moyenne des annonces des deux jours précédents.
          average[lastIndex] = (
            rows[lastIndex - 1].annonces + rows[lastIndex - 2].annonces
          ) / 2;
        }
      }
    }

    // Ajustement exceptionnel demandé pour les 28, 29 et 30 novembre 2026.
    // On utilise les comptes journaliers bruts, sans modifier les données API/Neon.
    const rawByDate = new Map(allRows.map(row => [row.date, row.annonces]));
    const rawCount = date => rawByDate.get(date);
    const specialDays = [
      {date: '2026-11-28', previous: '2026-11-26', current: '2026-11-27'},
      {date: '2026-11-29', previous: '2026-11-27', current: '2026-11-28'}
    ];
    specialDays.forEach(({date, previous, current}) => {
      const index = rows.findIndex(row => row.date === date);
      const a = rawCount(previous);
      const b = rawCount(current);
      if (index !== -1 && Number.isFinite(a) && Number.isFinite(b)) {
        average[index] = (a + b) / 2;
      }
    });
    const mondayIndex = rows.findIndex(row => row.date === '2026-11-30');
    const sundayCount = rawCount('2026-11-29');
    if (mondayIndex !== -1 && Number.isFinite(sundayCount)) {
      average[mondayIndex] = sundayCount;
    }

    const t = theme();

    const averageTrace = {
      x: rows.map(row => row.date),
      y: average,
      type: 'scatter',
      mode: 'lines+markers',
      name: 'Moyenne mobile · 3 jours',
      line: {
        color: t.blue,
        width: 3.5,
        shape: 'linear'
      },
      marker: {
        color: t.blue,
        size: 6
      },
      hovertemplate: '%{customdata}<br><b>%{y:.0f}</b> annonce(s) en moyenne<extra></extra>',
      customdata: rows.map(row => fullDate(row.date))
    };

    const span = rows.length;
    const tickStep =
      span <= 10 ? 1 :
      span <= 18 ? 2 :
      span <= 31 ? 3 :
      span <= 90 ? 7 :
      span <= 180 ? 14 :
      span <= 400 ? 30 :
      span <= 1000 ? 90 : 365;
    const tickvals = rows
      .filter((_, index) => index % tickStep === 0)
      .map(row => row.date);
    if (!tickvals.includes(rows.at(-1).date)) tickvals.push(rows.at(-1).date);

    const layout = {
      autosize: true,
      height: 285,
      margin: {l: 58, r: 18, t: 18, b: 58},
      paper_bgcolor: 'rgba(0,0,0,0)',
      plot_bgcolor: 'rgba(0,0,0,0)',
      font: {
        family: 'Inter, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
        color: t.ink,
        size: 11
      },
      hovermode: 'x unified',
      hoverlabel: {
        bgcolor: t.surface,
        bordercolor: t.line,
        font: {color: t.ink}
      },
      legend: {
        orientation: 'h',
        x: 0,
        y: 1.08,
        xanchor: 'left',
        yanchor: 'bottom',
        font: {size: 11}
      },
      xaxis: {
        type: 'date',
        tickmode: 'array',
        tickvals,
        ticktext: tickvals.map(value => dateLabel(value, span)),
        tickfont: {color: t.muted, size: 10},
        showgrid: false,
        zeroline: false,
        showline: false,
        fixedrange: false
      },
      yaxis: {
        title: {
          text: 'Nombre d’annonces',
          font: {color: t.muted, size: 11}
        },
        tickformat: ',d',
        rangemode: 'tozero',
        dtick: undefined,
        gridcolor: t.line,
        gridwidth: 1,
        zeroline: true,
        zerolinecolor: t.line,
        tickfont: {color: t.muted, size: 10},
        fixedrange: false
      },
      dragmode: false
    };

    const config = {
      responsive: true,
      displaylogo: false,
      displayModeBar: 'hover',
      scrollZoom: false,
      modeBarButtonsToRemove: ['lasso2d', 'select2d', 'autoScale2d']
    };

    // Ce script est le seul propriétaire de #weekly-count-chart.
    // Une seule courbe : moyenne mobile sur trois jours.
    // Plotly.react met à jour le graphique existant. Ne pas supprimer ses
    // enfants avant l'appel : cela détruit l'état interne de Plotly et peut
    // laisser le graphique vide lors d'un changement de période.
    Plotly.react(container, [averageTrace], layout, config);

    if (!resizeObserver) {
      resizeObserver = new ResizeObserver(() => {
        if (container.classList.contains('js-plotly-plot')) {
          Plotly.Plots.resize(container);
        }
      });
      resizeObserver.observe(container);
    }
  }

  function install() {
    if (!window.HakimoDiscovery) {
      setTimeout(install, 50);
      return;
    }

    const originalSetStats = window.HakimoDiscovery.setStats;
    window.HakimoDiscovery.setStats = stats => {
      marketStats = stats;
      originalSetStats(stats);
      draw();
    };

    const filter = $('#weekly-property');
    filter?.addEventListener('change', () => {
      currentKind = filter.value || 'tous';
      draw();
    });

    const periodFilter = $('#daily-chart-periods');
    periodFilter?.addEventListener('click', event => {
      const button = event.target.closest('[data-daily-period]');
      if (!button) return;
      currentPeriod = button.dataset.dailyPeriod || '1m';
      syncPeriodControls();
      draw();
    });
    syncPeriodControls();

    const observer = new MutationObserver(() => {
      if (marketStats) draw();
    });
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme']
    });

    if (marketStats) draw();
  }

  install();
})();
