const { defineConfig } = require("cypress");

module.exports = defineConfig({
  env: {
    do_reset_db: false,
    wait_db_reset: 60000,
    create_resources: true,
    run_extended_k8s_checks: false,
    manage_test_data_via_django_endpoint_views: true,
    invenio_url: 'https://invenio.serve-dev.scilifelab.se/',
    invenio_api_token: ''
  },

  e2e: {
    // switch to serve-dev base url to execute the integration tests on dev
    baseUrl: 'http://studio.127.0.0.1.nip.io:8080',
    // baseUrl: 'https://serve-dev.scilifelab.se',

    // Exclude the integration tests from CI
    // Remove it to execute it on dev
    excludeSpecPattern: [
        "cypress/e2e/integration-tests/*"
    ],

    setupNodeEvents(on, config) {
      // implement node event listeners here
      const logOptions = {
        printLogsToConsole: 'always',
      };

      require('cypress-terminal-report/src/installLogsPrinter')(on, logOptions);

      // Use /tmp instead of /dev/shm to avoid Chromium SIGBUS crashes on CI.
      on('before:browser:launch', (browser = {}, launchOptions) => {
        if (browser.family === 'chromium') {
          launchOptions.args.push('--disable-dev-shm-usage');
        }
        return launchOptions;
      });
    },
  },
});
