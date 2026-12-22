/**
 * On-demand loader for the heavy dashboard bundle (GridStack + ECharts).
 *
 * Keeps `itambox.js` lightweight on standard list/detail/form pages while
 * supporting both direct dashboard loads and `hx-boost` transitions.
 */
import { loadScriptOnce } from './lazy-script';

let dashboardLoaded = false;

function hasDashboardSurface(): boolean {
  return Boolean(
    document.getElementById('dashboard-grid') ||
      document.querySelector('.itambox-status-labels-chart, .itambox-asset-age-chart')
  );
}

function ensureDashboardBundle(): void {
  if (dashboardLoaded || !hasDashboardSurface()) {
    return;
  }
  const root = document.documentElement;
  const gridstackUrl = root.dataset.itamboxGridstackJs || '';
  const dashboardUrl = root.dataset.itamboxDashboardJs || '';
  if (!dashboardUrl) {
    return;
  }

  dashboardLoaded = true;
  const loadGridstack =
    typeof GridStack === 'undefined' && gridstackUrl ? loadScriptOnce(gridstackUrl) : Promise.resolve();
  loadGridstack
    .then(() => loadScriptOnce(dashboardUrl))
    .catch((error: unknown) => {
      dashboardLoaded = false;
      console.warn('Failed to load dashboard bundle:', error);
    });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', ensureDashboardBundle);
} else {
  ensureDashboardBundle();
}

document.addEventListener('htmx:afterSettle', ensureDashboardBundle);
