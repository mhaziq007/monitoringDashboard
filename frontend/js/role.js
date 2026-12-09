/* The signed-in account's role, set by ensureAuthenticated() from /api/auth/me.
   A viewer sees the dashboard but changes nothing: elements marked data-admin
   are hidden for it (css/components.css), and the server refuses its writes
   whatever the page shows. */

export function setRole(role) {
    document.documentElement.dataset.role = role === 'viewer' ? 'viewer' : 'admin';
}

export const isAdmin = () => document.documentElement.dataset.role !== 'viewer';
