/* Applies the saved theme before first paint (loaded as a blocking script in
   each page's <head>; a file, not inline, so the CSP can forbid inline
   scripts). js/theme.js handles changes. */
try {
    var choice = localStorage.getItem('theme');
    document.documentElement.dataset.theme = choice === 'light' || choice === 'dark' ? choice
        : (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
} catch (e) {
    document.documentElement.dataset.theme = 'dark';
}
