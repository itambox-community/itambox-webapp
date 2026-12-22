/**
 * ITAMbox JS entry point — imports all application modules for bundling.
 * Vendor JS (htmx, bootstrap, GridStack, TomSelect) is loaded separately
 * via <script> tags in base.html to preserve global assignments.
 */
import './state';
import './theme';
import './toasts';
import './slug-handling';
import './filter-toggle';
import './batch-actions';
import './object-selector';
import './table-config';
import './form-dirty';
import './specification-editor';
import './form-submit-loading';
import './sidebar';
import './dashboard-loader';
import './modal-handler';
import './accessibility';
import './boost-guard';
import './audit';
import './scanner';
import './scan-basket';
import './form-toggles';
import './report-designer';
import './object-detail';
import './object-import';
import './permission-matrix';
import './beta-banner';
import './command-k';
import './inline-actions';
import './bulk-receive';
import './audit-basket';
import './membership-form';

