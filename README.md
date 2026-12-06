<p align="center">
   <a href="https://opensource.org/license/apache-2-0/">
      <img alt="Licence: Apache 2.0" src="https://img.shields.io/badge/License-Apache_2.0-yellow.svg">
   </a>
   <a href="[https://opensource.org/licenses/MIT](https://github.com/psf/black)">
      <img alt="Code style: black" src="https://img.shields.io/badge/code%20style-black-000000.svg">
   </a>
   <br />
      <img alt="Pre-commit" src="https://github.com/ScilifelabDataCentre/serve/actions/workflows/pre-commit.yaml/badge.svg?branch=develop">
      <img alt="CI" src="https://github.com/ScilifelabDataCentre/serve/actions/workflows/ci.yaml/badge.svg?branch=develop">
      <img alt="End2end tests" src="https://github.com/ScilifelabDataCentre/serve/actions/workflows/e2e-tests.yaml/badge.svg?branch=develop">

</p>

# SciLifeLab Serve

SciLifeLab Serve ([https://serve.scilifelab.se](https://serve.scilifelab.se)) is a platform offering machine learning model serving, app hosting (Shiny, Streamlit, Dash, etc.), web-based integrated development environments, and other tools to life science researchers affiliated with a Swedish research institute. It is developed and operated by the [SciLifeLab Data Centre](https://github.com/ScilifelabDataCentre), part of [SciLifeLab](https://scilifelab.se/). See [this page for information about funders and mandate](https://serve.scilifelab.se/about/).

This repository contains source code for the main Django application of SciLifeLab Serve.

## Reporting bugs and requesting features

If you are using SciLifeLab Serve and notice a bug or if there is a feature you would like to be added feel free to [create an issue](https://github.com/ScilifelabDataCentre/serve/issues/new/choose) with a bug report or feature request.

## Development and contributions

SciLifeLab Serve is built with [Django](https://github.com/django/django) and uses [Kubernetes](https://kubernetes.io/) [API](https://kubernetes.io/docs/concepts/overview/kubernetes-api/) to control resources on a dedicated Kubernetes cluster (located at and administered by KTH Royal Institute of Technology on behalf of SciLifeLab Data Centre). It is possible to deploy SciLifeLab Serve on your own machine and connect it to a locally running Kubernetes cluster. Below you can find information on how to set up a local development environment.

We welcome contributions to the code. When you want to make a contribution please fork this repository and use the `develop` branch as a starting point for your changes/additions. Once done, please send a pull request against the `develop` branch. The pull requests will be reviewed by our team of developers.

The  `main` branch contains code behind the version that is currently deployed in production - https://serve.scilifelab.se. The branches `develop` and `staging` contain current development versions at different stages.

### Local development setup

There are multiple ways to set up a local development environment for SciLifeLab Serve. Below you can find instructions on how to set up a local development environment using Docker Compose or Rancher Desktop.

Both have their pros and cons. Docker Compose is easier to set up but does not provide a full Kubernetes environment. Rancher Desktop provides a full Kubernetes environment but is more complex to set up.

### Deploy Serve for local development with Docker Compose

It is possible to deploy and work with the user interface of Serve without a running Kubernetes cluster, in that case you can skip the step related to that below. However, in order to be able to deploy and modify resources (apps, notebooks, persistent storage, etc.) a running local cluster is required; it can be created for example with [microk8s](https://microk8s.io/).

1. Clone this repository locally:
```
$ git clone https://github.com/ScilifelabDataCentre/serve
$ cd serve
```

2. Create a copy of the .env template file

```
$ cp .env.template .env
```

3. Add your cluster configurations

Add a file `cluster.conf` with cluster configuration at the root. For example, if you are using microk8s, you can use:

```
$ microk8s config > cluster.conf
```

4. Modify the settings file for the Django project - `studio/settings.py`.

The only setting that is required to change is AUTH_DOMAIN, set this to be your local IP (not localhost). By default the service URL will then be http://studio.127.0.0.1.nip.io:8080

Note that certain features will not work if using localhost since Serve apps depends on an external ingress controller. Therefore, it can be useful to use a wildcard dns such as [nip.io](http://nip.io). For example, if your local IP is 192.168.1.10 then your domain field becomes `192.168.1.10.nip.io`.

5. Build image

Since we are dealing with private repos, we need to mount one or several ssh keys to the docker build. Luckily Docker BuildKit has this feature but unfortunately docker compose does not. Therefore we need to build studio first with docker build:

```
$ DOCKER_BUILDKIT=1 docker build -t studio:develop . --ssh=default
```
This assumes you have the correct ssh key in your ssh-agent. If you like to give a specific key replace default with the path to your key.

Helm and kubectl use checksum-verified official binaries. Update their Dockerfile pins, then rebuild and rescan.
`CLUSTER_VERSION=1.37.1` selects validation schemas; kubectl targets the same version. E2E uses MicroK8s 1.36/stable until its 1.37 channel is available, within the supported one-minor difference.

6. Finally, fire up Serve with compose:

```
$ docker compose up -d
```

You can also spin up Serve locally in profiling mode. You just need to set the following variables in your `.env` file:

```
PROFILING=stackn:profiling
PROFILING_BUILD=stackn-profiling
PROFILING_ENABLED=true
```

### Deploy Serve for local development with Rancher Desktop

Start with instructions in [Serve Charts > How to Deploy](https://github.com/ScilifelabDataCentre/serve-charts?tab=readme-ov-file#how-to-deploy) and come back here when you get to the point of building the studio image.

Again, this setup assumes you have [Rancher Desktop](https://rancherdesktop.io/) installed and running.

```bash
$ git clone git@github.com:ScilifelabDataCentre/stackn.git
$ cd stackn
$ git checkout develop
$ cp .env.template .env
$ cp ~/.kube/config cluster.conf
$ cp ~/.ssh/id_rsa.pub id_rsa.pub
$ cat Dockerfile local.Dockerfile > local_.dockerfile
$ nerdctl build --namespace k8s.io -t mystudio -f local_.dockerfile .
```

Now continue setting up serve charts until you get to the PyCharm setup.

##### PyCharm setup

> Prerequisite: This setup assumes you have PyCharm Professional installed.

1. Do this weirdness due to [this](https://youtrack.jetbrains.com/issue/PY-55338/Connection-to-python-console-refused-with-docker-interpreter-on-Linux)
    1. go to Help | Find Action | Registry
    2. disable python.use.targets.api
    3. recreate the interpreter from scratch
2. Setup ssh interpreter
```bash
# This will open ssh connection from the pod to our host machine
# Because we made everything super NOT secure for local development you can ssh there without password and as root
$ sudo kubectl port-forward svc/serve-studio 22:22
```
3. Set up the interpreter in PyCharm
    1. Go to `PyCharm | Settings | Project: stackn | Python Interpreter`
    2. Add new interpreter
    3. Choose SSH
    4. Host: localhost
    5. Port: 22
    6. Username: root
    7. Auth type: Password
    8. Password: root
    9. Interpreter path: /opt/venv/bin/python
    10. Python interpreter path: /opt/venv/bin/python
    11. **Important** Don't accept synchronization option from PyCharm. There is no need for it because we already synchronize the code with the pod using volume mounts provided by Rancher Desktop.
4. Set up the environment variables
    1. Go to Run | Edit Configurations
    2. Add new configuration
    3. Choose `Django server`
    4. Name: `Serve`
    5. Host: `0.0.0.0`
    6. Port: `8080`
    7. Click Modify options and select `No reload` and `Environment variables`
    8. Add environment variables from the studio pod
    9. Make sure the Working directory is /app.
    10. The Path mappings should be /path/to/your/stackn=/app.

```bash
$ kubectl get po
# find the studio pod serve-studio-123
$ kubectl exec -it <serve-studio-123> -- /bin/bash
# Run migrations
# For simplicity just run sh scripts/run_web.sh
$ sh scripts/run_web.sh
# And then stop the process when the server is running

# Now you are in the studio container
# Type env
$ env
# Copy the whole output in to the pycharm environment configuration
```

Copy environment variables to the PyCharm Django configuration. The environment variables need to be separated by a semi-colon. To achieve this, click on the list icon in the Environment variables input box and then in the popup, click paste.

Make sure that the Django Framework settings in PyCharm are correctly setup.
To check, go to  PyCharm | Settings | Languages & Frameworks | Django and check the following settings
- Enable Django Support should be checked.
- Django project root should be `/path/to/your/stackn`
- Settings should be `studio/settings.py`
- Manage script should be `manage.py`

Now that you are done, you can run Django server using PyCharm and access the studio at [http://studio.127.0.0.1.nip.io/](http://studio.127.0.0.1.nip.io/)

### Harbor image registry

Harbor is optional and off by default. To use it as a cache for public Docker Hub
and GHCR images, add these settings to `.env`:

```dotenv
HARBOR_REGISTRY_HOST=harbor.serve-dev.scilifelab.se
HARBOR_PROXY_CACHE_ENABLED=true
HARBOR_DOCKERHUB_PROJECT=docker.io
HARBOR_GHCR_PROJECT=ghcr.io
```

Use the hostname without `https://` or a path. The Harbor projects must allow
anonymous pulls, so no credentials are needed. Recreate the Compose services
after changing `.env`. For cluster deployments, use `studio.harbor` in the Serve
Helm chart instead.

Users can keep entering their usual image addresses. Serve tries Harbor first
and falls back to Docker Hub or GHCR if it cannot use the cache.

## Testing

The automated tests in this project consist of unit tests, end2end UI tests and integration tests.

### Unit tests

The unit tests are written in Python and located in several /tests/ directories under each applicable part of the codebase. The tests are automatically executed as part of git workflows. You may also run them manually in this manner using docker compose:

```bash
docker compose up -d --build
docker compose run unit-tests
```

#### Unit test relying on external resources (part of the integration testing suite)

In order to run unit tests that are marked as integration ones, you need to change `unit-test` command in the `docker-compose` file. Change this:

```yaml
  unit-tests:
    ...
    command: ["pytest", "-n", "auto", "-m", "not integration"]
```

To this:

```yaml
  unit-tests:
    ...
    command: ["pytest", "-n", "auto"]
```

If you want to create a test that relies on some external resources like API, use `@pytest.mark.integration` pytest marker.


### End2End tests

UI end2end tests and Integration tests use the [Cypress](https://www.cypress.io/) framework and are implemented in javascript. Both require that the System Under Test (SUT), e.g. the Serve application, is running on the targeted machine as configured by the baseUrl setting. This means that if you want to run the tests locally you need to have Serve installed and running on your machine.

The UI end2end are automatically executed as part of git workflows. You may also run them manually in this manner after first installing Cypress on your machine:

```bash
# Run in a browser:
npx cypress open

# Or, run headlessly in the terminal:
npx cypress run
```

The Integration tests however are not run in a git workflow as these tests require more resources and time to execute. You may run them against a development or staging server in this manner:

First edit the cypress.config.js file to specify to run the integration tests:
```bash
# make sure this is set to true:
manage_test_data_via_django_endpoint_views: true

# change the baseUrl as necessary:
baseUrl: '<URL of the dev or staging environment>',

# comment out the excelude integration-tests pattern:
    excludeSpecPattern: [
      //  "cypress/e2e/integration-tests/*"
    ],
```

Then to run the integration tests:
```bash
npx cypress open
```

#### Adding a new end2end UI test

UI specs live in `cypress/e2e/ui-tests/` as `*.cy.js` files.

- **Adding tests to an existing spec file** needs no other changes — that file already runs in CI.
- **Adding a new spec file** also requires registering it in the workflow. The `E2E-tests` workflow (`.github/workflows/e2e-tests.yaml`) shards specs across parallel runner jobs using explicit file lists under `strategy.matrix.shard`. A new file that is not added to one of those lists will silently not run. Add it to the lightest shard, or give it its own entry if it is heavy.

Follow the conventions used by the existing specs:

- Log in with `cy.loginViaApi(...)` (cached per session).
- Create and tear down test data with the helper commands in `cypress/support/commands.js` (e.g. `populateTestUser` / `populateTestProject` / `populateTestApp` and the matching `cleanup*`), which seed via the Django devtools endpoints.
- For tests that create projects or deploy apps: those resources are provisioned asynchronously by Celery and Kubernetes, which is slower in CI than locally. Put a long timeout on the specific "app is visible / status is Running" assertions (see `longCmdTimeoutMs` and the `verifyAppStatus` helper in the existing specs) instead of raising the global command timeout.

### Accessibility checks

We try to catch accessibility problems in two ways:

- `pre-commit run --all-files` runs a quick template check. It catches simple issues such as missing image alt text, missing page titles, missing `lang` attributes, and `javascript:` links.
- The `Accessibility checks` CI job runs Pa11y against the Docker Compose setup for the pull request. It seeds a small user/project fixture with `python manage.py seed_a11y_data`, then checks public pages and logged-in project, settings, and app creation pages.

To run the same rendered-page check locally, start Serve, add the fixture data, and point Pa11y at your local URL:

```bash
docker compose up -d --build
docker exec studio python manage.py seed_a11y_data
npm install -g pa11y-ci
STUDIO_URL=http://studio.127.0.0.1.nip.io:8080 pa11y-ci --config .github/pa11y.config.cjs
```

Pa11y fails the `Accessibility checks` job when it finds issues. The details are visible directly in the PR check logs.

### ERD for Pydantic models

We make use of Pydantic models in Serve's source code. Follow the steps below to generate an entity-relationship diagram.

```Bash
# Have Graphviz installed on your machine and in relevant paths
brew install graphviz # Mac
export CFLAGS=-I$(brew --prefix graphviz)/include
export LDFLAGS=-L$(brew --prefix graphviz)/lib

# Install Python modules for visualisation
pip install pygraphviz
pip install erdantic

# Generate an ERD for the Pydantic models
erdantic doi_minting.services.schemas.InvenioRecord -o invenio_record.png
```


## Contact information

To get in touch with the development team behind SciLifeLab Serve send us an email: serve@scilifelab.se.
