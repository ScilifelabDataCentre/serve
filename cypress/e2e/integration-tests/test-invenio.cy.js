describe("Test Invenio integration", () => {

    // Integration tests
    // This test class tests the integration between Serve, InvenioRDM, DataCite.
    // Hence, Serve needs to run with DOI minting NOT in mock mode.

    // The default command timeout should not be so long
    // Instead use longer timeouts on specific commands where deemed necessary and valid
    const defaultCmdTimeoutMs = 10000
    // The longer timeout is often used when waiting for k8s operations to complete
    const longCmdTimeoutMs = 180000

    // If any previous test is failed then that app will remain.
    // this may fail the next test too.
    // So, before starting a next test, we are ensuring
    // one more time that the previous app is deleted.
    const deleteAppIfExists = (app_name, project_name) => {

        cy.fixture('users.json').then(function (data) {
            cy.loginViaApi(data.superuser.email, data.superuser.password)

            cy.visit("/projects/");

            cy.contains('.card-title', project_name)
                .parents('.card-body')
                .siblings('.card-footer')
                .find('a:contains("Open")')
                .first()
                .click();

            // check if app exists
            cy.get('body').then(($body) => {
                if ($body.find(`tr:contains("${app_name}")`).length) {
                    cy.log(`Deleting existing app as superuser: ${app_name}`);

                    // delete workflow
                    cy.get(`tr:contains("${app_name}")`)
                        .should('be.visible')
                        .find('i.ellipsis.vertical.icon')
                        .click();

                    cy.get(`tr:contains("${app_name}")`)
                        .should('be.visible')
                        .find('a.confirm-delete')
                        .click();

                    cy.get('button').should('be.visible').contains('Delete').click();

                    // verify deletion
                    cy.contains(`tr:contains("${app_name}")`).should('not.exist');
                    cy.log(`Successfully deleted app: ${app_name}`);
                }
                else {
                    cy.log(`No app named "${app_name}" found - skipping deletion`);
                }
            });

            cy.loginViaApi(data.deploy_app_user.email, data.deploy_app_user.password)
        });
    };

    // user: e2e_tests_deploy_app_user
    let users
    let TEST_USER_DATA
    let TEST_SUPERUSER_DATA
    const TEST_PROJECT_DATA = {
        project_name: "e2e-deploy-app-test",
        project_description: "e2e-deploy-app-test-desc",
    };

    // ---------------------------------------------------------------
    // Shared test data
    // ---------------------------------------------------------------
    const project_name = "e2e-deploy-app-test"
    const app_name = "e2e-invenio-example"
    const app_type = "Custom App"

    const image_name = "ghcr.io/scilifelabdatacentre/example-streamlit:latest"
    const image_name_two = "ghcr.io/scilifelabdatacentre/example-streamlit:230921-1443"
    const keyword = "Antigens"
    const keyword_two = "Antibodies"
    const keyword_three = "Blood Cells"
    const creator = { first_name: "Jane", last_name: "Doe", affiliation: "Example Research Institute", orcid: "https://orcid.org/0000-0002-1584-4316" }
    const creator_two = { first_name: "John", last_name: "Doe", affiliation: "Uppsala University" }
    const funder = { org: "Swedish Research Council", number: "12345", title: "Some title", url: "https://award.aw" }
    const funder_two = { org: "Healthcare in Sweden", number: "67890", title: "Another title", url: "https://award.aw" }
    const publication_doi = "10.1038/s41467-022-33050-0"
    const publication_doi_two = "10.1101/2026.01.01.123456"
    const dataset_doi = "10.17044/scilifelab.16677252"

    const LANGUAGES = {
        swe: { name: "Swedish", datacite: "sv" },
        eng: { name: "English", datacite: "en" },
    }
    const languageOf = (code) => {
        if (!(code in LANGUAGES)) throw new Error(`Unknown language code: ${code}`)
        return LANGUAGES[code]
    }
    const orcidId = (orcid_url) => orcid_url.split('/').pop()

    // ---------------------------------------------------------------
    // Expected states
    // users is only set in before(), so build these inside each test.
    // ---------------------------------------------------------------
    const buildExpected = () => {
        // The owner is added automatically by Serve. In this environment the username is the email address.
        const owner = { first_name: users.deploy_app_user.email, last_name: "Owner", is_owner: true }

        const afterCreate = {
            name: app_name,
            description: "e2e-sync-Serve-and-Invenio-description",
            source_code_url: "https://source.org",
            image: image_name,
            port: "8501",
            language: "swe",
            keywords: [keyword, keyword_two],
            creators: [owner, creator, creator_two],
            funders: [funder],
            publications: [publication_doi],
            datasets: [dataset_doi],
        }

        // Must match the changes made in updateMetadata()
        const afterUpdate = {
            ...afterCreate,
            language: "eng",
            keywords: [keyword, keyword_two, keyword_three],
            creators: [owner, creator],
            funders: [funder, funder_two],
            publications: [publication_doi, publication_doi_two],
            datasets: [],
        }

        // Must match the changes made in changeImage()
        const afterImageChange = {
            ...afterUpdate,
            image: image_name_two,
            port: "8502",
        }

        return { afterCreate, afterUpdate, afterImageChange }
    }

    // ---------------------------------------------------------------
    // Navigation
    // ---------------------------------------------------------------
    const openProject = () => {
        cy.visit("/projects/")
        cy.contains('.card-title', project_name).parents('.card-body').siblings('.card-footer').find('a:contains("Open")').first().click()
    }

    const openAppMenu = (menu_label) => {
        openProject()
        cy.contains('tr', app_name).find('i.ellipsis.vertical.icon').click()
        cy.contains('tr', app_name).find('a').contains(menu_label).click()
    }

    // ---------------------------------------------------------------
    // Form helpers
    // ---------------------------------------------------------------
    const openModalForm = (btn_element_name, modal_element_id) => {
        cy.get(btn_element_name).should('be.visible').click()
        cy.focused().should('have.id', modal_element_id)
    }

    const addKeywords = (...keywords) => {
        keywords.forEach((keyword) => {
            cy.get('#div_id_invenio_tags').should('be.visible').within(() => {
                cy.get('input[placeholder*="Start typing"]').should('be.visible').type(keyword)
                cy.contains('.dropdown-menu .dropdown-item', keyword, { timeout: 10000 }).should('be.visible').click()
                cy.contains('.badge', keyword).should('exist')
            })
        })
    }

    const addCreators = (...creators) => {
        creators.filter(c => !c.is_owner).forEach(creator => {
            openModalForm('#addCreatorBtn', 'creatorsModal')
            cy.contains('.modal-content', 'Add creator').within(() => {
                if (creator.orcid) {
                    const creator_fullname = `${creator.first_name} ${creator.last_name}`
                    cy.get('#newCreatorOrcid').should('be.visible').click().type(orcidId(creator.orcid))
                    cy.get('#orcidSuggestions .list-group-item', { timeout: 30000 }).should('be.visible').first().should('contain', creator_fullname).click()
                    cy.get('#newCreatorOrcid').should('have.value', creator.orcid)
                    cy.get('#newCreatorAffiliation').should('have.value', creator.affiliation)
                    cy.get('#newCreatorName').should('have.value', creator.first_name)
                    cy.get('#newCreatorLastName').should('have.value', creator.last_name)
                } else {
                    cy.get('#newCreatorName').click().type(creator.first_name)
                    cy.get('#newCreatorName').should('have.value', creator.first_name)
                    cy.get('#newCreatorLastName').click().type(creator.last_name)
                    cy.get('#newCreatorLastName').should('have.value', creator.last_name)
                    cy.get('#newCreatorAffiliation').should('be.visible').type(creator.affiliation)
                    cy.contains('#affiliationSuggestions .list-group-item', creator.affiliation, { timeout: 10000 })
                        .should('be.visible')
                        .click()
                }
                cy.get('#saveCreatorBtn').should('not.be.disabled').click()
            })
        })
    }

    const removeCreator = (creator) => {
        cy.contains('li[data-creator-index]', `${creator.first_name} ${creator.last_name}`)
            .find('[data-remove-creator]')
            .click()
    }

    const addFunders = (...funders) => {
        funders.forEach(funder => {
            openModalForm('#addFunderBtn', 'funderModal')
            cy.contains('.modal-content', 'Add funder').should('be.visible').within(() => {
                cy.get('#awardNumberInput').should('be.visible').type(funder.number)
                cy.get('#awardNumberInput').should('have.value', funder.number)
                cy.get('#awardTitleInput').should('be.visible').type(funder.title)
                cy.get('#awardTitleInput').should('have.value', funder.title)
                cy.get('#awardUrlInput').should('be.visible').click().type(funder.url)
                cy.get('#awardUrlInput').should('have.value', funder.url)
                cy.get('#funderNameInput').should('be.visible').click().type(funder.org)
                cy.get('#funderNameInput').should('have.value', funder.org)
                cy.get('#funderResults button', { timeout: 10000 })
                    .filter((_, button) => button.querySelector('div')?.textContent.trim() === funder.org)
                    .should('have.length', 1)
                    .should('be.visible')
                    .click()
                cy.get('#saveFunderBtn').should('not.be.disabled').click()
            })
        })
    }

    const addPublications = (...dois) => {
        dois.forEach(doi => {
            openModalForm('#addRelatedPublicationBtn', 'relatedPublicationModal')
            cy.contains('.modal-content', 'Add publication or preprint').should('be.visible').within(() => {
                cy.get('#publicationDoiInput').should('be.visible').type(doi)
                cy.get('#publicationTypeInput').select('Preprint').should('have.value', 'Preprint')
                cy.get('#saveRelatedPublicationBtn').should('not.be.disabled').click()
            })
        })
    }

    const addDatasets = (...dois) => {
        dois.forEach(doi => {
            openModalForm('#addRelatedDatasetBtn', 'relatedDatasetModal')
            cy.contains('.modal-content', 'Add dataset').should('be.visible').within(() => {
                cy.get('#datasetDoiInput').should('be.visible').type(doi)
                cy.get('#saveRelatedDatasetBtn').should('not.be.disabled').click()
            })
        })
    }

    const removeDataset = (doi) => {
        cy.contains('#relatedDatasetsList', doi).find('[data-remove]').click()
    }

    // Fills in the create form and submits it with the given submit function.
    const createApp = (expected, visibility, submit) => {
        openProject()
        cy.get('div.card-body:contains("' + app_type + '")').siblings('.card-footer').find('a:contains("Create")').click()
        cy.get('#id_name').type(expected.name)
        cy.get('#id_description').type(expected.description)
        addKeywords(...expected.keywords)
        addCreators(...expected.creators)
        addFunders(...expected.funders)
        addPublications(...expected.publications)
        addDatasets(...expected.datasets)
        cy.get('#id_language').select(expected.language)
        cy.selectAppVisibility(visibility)
        cy.get('#id_port').type(expected.port)
        cy.get('#id_image').type(expected.image)
        cy.get('#id_source_code_url').type(expected.source_code_url)
        submit()
    }

    // ---------------------------------------------------------------
    // External APIs
    // ---------------------------------------------------------------
    const invenioRequest = (path, options = {}) => cy.request({
        url: `${Cypress.env('invenio_url')}${path}`,
        headers: { Authorization: `Bearer ${Cypress.env('invenio_api_token')}` },
        ...options,
    })

    const getAppIdFromUrl = () =>
        cy.url().should('contain', '/apps/details/').then((url) => url.split('/').filter(Boolean).pop())

    // ---------------------------------------------------------------
    // Verification
    // ---------------------------------------------------------------
    const verifyInvenioRecord = (md, expected) => {
        expect(md.title).to.eq(expected.name)

        // Creators. The owner is only checked on the details page.
        expect(md.creators, 'Invenio creators').to.have.length(expected.creators.length)
        expected.creators.forEach((c, i) => {
            if (c.is_owner) return
            const actual = md.creators[i]
            expect(actual.person_or_org.given_name).to.eq(c.first_name)
            expect(actual.person_or_org.family_name).to.eq(c.last_name)
            expect(actual.affiliations[0].name).to.eq(c.affiliation)
            if (c.orcid) {
                expect(actual.person_or_org.identifiers).to.deep.include({ scheme: 'orcid', identifier: orcidId(c.orcid) })
            } else {
                expect(actual.person_or_org.identifiers || []).to.be.empty
            }
        })

        // Related publications, datasets and the Docker image
        const related = md.related_identifiers.map(r => ({
            identifier: r.identifier,
            scheme: r.scheme,
            relation: r.relation_type.id,
            type: r.resource_type && r.resource_type.id,
        }))
        const supplements = related.filter(r => r.relation === 'issupplementto' && r.scheme === 'doi')
        expect(supplements.map(r => r.identifier), 'Invenio related publications and datasets')
            .to.have.members([...expected.publications, ...expected.datasets])
        expected.publications.forEach(doi => {
            expect(supplements).to.deep.include({ identifier: doi, scheme: 'doi', relation: 'issupplementto', type: 'publication-preprint' })
        })
        expected.datasets.forEach(doi => {
            expect(supplements).to.deep.include({ identifier: doi, scheme: 'doi', relation: 'issupplementto', type: 'dataset' })
        })
        expect(related).to.deep.include({ identifier: `https://${expected.image}`, scheme: 'url', relation: 'isvariantformof', type: 'software' })

        expect(md.subjects.map(s => s.subject)).to.have.members(expected.keywords)
        expect(md.languages.map(l => l.id)).to.include(expected.language)

        expect(md.funding, 'Invenio funding').to.have.length(expected.funders.length)
        expected.funders.forEach(f => {
            const actual = md.funding.find(x => x.funder.name === f.org)
            expect(actual, `Invenio funding for ${f.org}`).to.exist
            expect(actual.award.number).to.eq(f.number)
        })

        const tech = md.additional_descriptions.find(d => d.type.id === 'technical-info').description
        expect(tech).to.contain(`Docker image: ${expected.image}`)
        expect(tech).to.contain(`Docker image port: ${expected.port}`)
        expect(tech).to.contain(`App source code URL: ${expected.source_code_url}`)
    }

    // ---------------------------------------------------------------
    // Hooks
    // ---------------------------------------------------------------
    before({ defaultCommandTimeout: defaultCmdTimeoutMs }, () => {
        cy.logf("Begin before() hook", Cypress.currentTest)

        if (Cypress.env('manage_test_data_via_django_endpoint_views') === true) {
            cy.log("Populating test data via Django endpoint");
            cy.fixture('users.json').then(function (data) {
                TEST_USER_DATA = data.deploy_app_user
                TEST_SUPERUSER_DATA = data.superuser
                cy.populateTestUser(TEST_USER_DATA)
                cy.populateTestSuperUser(TEST_SUPERUSER_DATA)
                cy.populateTestProject(TEST_USER_DATA, TEST_PROJECT_DATA)
            })
        }
        else {
            // do db reset if needed
            if (Cypress.env('do_reset_db') === true) {
                cy.logf("Resetting db state. Running db-reset.sh", Cypress.currentTest)
                cy.exec("./cypress/e2e/db-reset.sh")
                cy.wait(Cypress.env('wait_db_reset'))
            }
            else {
                cy.logf("Skipping resetting the db state.", Cypress.currentTest)
            }
            // seed the db with a user
            cy.visit("/")
            cy.logf("Running seed-deploy-app-user.py", Cypress.currentTest)
            cy.exec("./cypress/e2e/db-seed-deploy-app-user.sh")
            // username in fixture must match username in db-reset.sh
            cy.fixture('users.json').then(function (data) {
                users = data
                cy.loginViaApi(users.deploy_app_user.email, users.deploy_app_user.password)
            })
            cy.createBlankProject(project_name)
        }

        cy.logf("End before() hook", Cypress.currentTest)
    })

    beforeEach(() => {
        cy.logf("Begin beforeEach() hook", Cypress.currentTest)

        // username in fixture must match username in db-reset.sh
        cy.logf("Logging in", Cypress.currentTest)
        cy.fixture('users.json').then(function (data) {
            users = data
            cy.loginViaApi(users.deploy_app_user.email, users.deploy_app_user.password)
        })

        cy.logf("End beforeEach() hook", Cypress.currentTest)
    })

    // ---------------------------------------------------------------
    // Public app
    // ---------------------------------------------------------------
    // This test is based on Test case 117.
    // https://scilifelab.atlassian.net/wiki/spaces/AIportal/pages/4545970260/Test+case+117+Invenio+and+Serve+integration+test
    it("Verify app metadata synchronization between Serve and Invenio for public app", { defaultCommandTimeout: defaultCmdTimeoutMs }, () => {
        const createResources = Cypress.env('create_resources')
        const expected = buildExpected()

        const submitAndWaitUntilRunning = () => {
            cy.submitAppForm()
            cy.url({ timeout: longCmdTimeoutMs }).should('contain', '/apps/details/')
            cy.get('#deployment-app-status').should('contain', 'Running')
        }

        // Keep in sync with expected.afterUpdate
        const updateMetadata = () => {
            openAppMenu('Settings')
            addKeywords(keyword_three)
            removeCreator(creator_two)
            addFunders(funder_two)
            cy.get('#id_language').select('eng')
            addPublications(publication_doi_two)
            removeDataset(dataset_doi)
            submitAndWaitUntilRunning()
        }

        // Keep in sync with expected.afterImageChange
        const changeImage = (image, port) => {
            openAppMenu('Settings')
            cy.get('#id_image').clear().type(image)
            cy.get('#id_port').clear().type(port)
            submitAndWaitUntilRunning()
        }

        const getInvenioRecord = (app_id) =>
            invenioRequest(`api/records?q="scilifelab-serve:${app_id}"&sort=newest`).then(({ body }) => {
                const hits = body.hits.hits.filter(h => h.metadata.title === app_name)
                expect(hits, 'Invenio records for this app').to.have.length(1)
                return hits[0]
            })

        const dataciteGet = (doi, retries = 10) => cy.request({
            url: `https://api.test.datacite.org/dois/application/vnd.datacite.datacite+json/${doi}`,
            failOnStatusCode: false
        }).then((response) => {
            if (response.status == 404 && retries > 0) {
                cy.wait(5000)
                return dataciteGet(doi, retries - 1)
            }
            expect(response.status, 'DOI found in DataCite').to.eq(200)
            return response.body
        })

        const verifyDataciteRecord = (dc, app_id, expected) => {
            expect(dc.state).to.eq('findable')
            expect(dc.titles[0].title).to.eq(expected.name)
            expect(dc.identifiers).to.deep.include({ identifier: `scilifelab-serve:${app_id}`, identifierType: 'Other' })
            const abstract = dc.descriptions.find(d => d.descriptionType === 'Abstract')
            expect(abstract.description).to.eq(expected.description)

            // Creators. The owner is only checked on the details page.
            expect(dc.creators, 'DataCite creators').to.have.length(expected.creators.length)
            expected.creators.forEach((c, i) => {
                if (c.is_owner) return
                const actual = dc.creators[i]
                expect(actual.givenName).to.eq(c.first_name)
                expect(actual.familyName).to.eq(c.last_name)
                expect(actual.affiliation[0].name).to.eq(c.affiliation)
                if (c.orcid) {
                    expect(actual.nameIdentifiers).to.deep.include({ nameIdentifier: orcidId(c.orcid), nameIdentifierScheme: 'ORCID' })
                } else {
                    expect(actual.nameIdentifiers).to.be.empty
                }
            })

            // Related publications, datasets and the Docker image
            const supplements = dc.relatedIdentifiers.filter(r => r.relationType === 'IsSupplementTo' && r.relatedIdentifierType === 'DOI')
            expect(supplements.map(r => r.relatedIdentifier), 'DataCite related publications and datasets')
                .to.have.members([...expected.publications, ...expected.datasets])
            expected.publications.forEach(doi => {
                expect(supplements).to.deep.include({ relationType: 'IsSupplementTo', relatedIdentifier: doi, resourceTypeGeneral: 'Preprint', relatedIdentifierType: 'DOI' })
            })
            expected.datasets.forEach(doi => {
                expect(supplements).to.deep.include({ relationType: 'IsSupplementTo', relatedIdentifier: doi, resourceTypeGeneral: 'Dataset', relatedIdentifierType: 'DOI' })
            })
            expect(dc.relatedIdentifiers).to.deep.include({
                relationType: 'IsVariantFormOf',
                relatedIdentifier: `https://${expected.image}`,
                resourceTypeGeneral: 'Software',
                relatedIdentifierType: 'URL'
            })

            expect(dc.subjects.map(s => s.subject)).to.include.members(expected.keywords)
            expect(dc.language).to.eq(languageOf(expected.language).datacite)

            expect(dc.fundingReferences, 'DataCite funding').to.have.length(expected.funders.length)
            expected.funders.forEach(f => {
                const actual = dc.fundingReferences.find(x => x.funderName === f.org)
                expect(actual, `DataCite funding for ${f.org}`).to.exist
                expect(actual.awardNumber).to.eq(f.number)
            })

            const tech = dc.descriptions.find(d => d.descriptionType === 'TechnicalInfo').description
            expect(tech).to.contain(`Docker image: ${expected.image}`)
            expect(tech).to.contain(`App source code URL: ${expected.source_code_url}`)
        }

        const verifyAppDetails = (app_id, doi, expected) => {
            cy.visit("/apps/")
            cy.get('input.search-input-filter:visible').should('have.length', 1).type(expected.name)
            cy.get(`#app-details-${app_id}`).should('be.visible').click()

            cy.contains('.card', 'Record description').within(() => {
                cy.contains('dt', 'Title').next('dd').should('contain', expected.name)
                cy.contains('dt', 'DOI').next('dd').should('contain', doi.toLowerCase())
                cy.contains('dt', 'Description').next('dd').should('contain', expected.description)
                cy.contains('dt', 'Source code').next('dd').should('contain', expected.source_code_url)
                cy.contains('dt', 'Docker image').next('dd').should('contain', expected.image)
                cy.contains('dt', 'Language').next('dd').should('contain', languageOf(expected.language).name)

                cy.get('.tag-name').should(($tags) => {
                    const shown = [...$tags].map(el => el.innerText.trim())
                    expect(shown).to.have.members(expected.keywords)
                })

                cy.contains('dt', 'Funding')
                    .next('dd')
                    .find('a')
                    .should(($links) => {
                        const shown = [...$links].map(el => el.innerText.trim())
                        expect(shown).to.have.members(expected.funders.map(f => f.org))
                    })
            })

            cy.contains('.card', 'Creators').within(() => {
                cy.get('.card-username').should(($names) => {
                    const shown = [...$names].map(el => el.innerText.trim())
                    expect(shown).to.deep.eq(expected.creators.map(c => `${c.last_name}, ${c.first_name}`))
                })
                expected.creators
                    .filter(c => c.orcid)
                    .forEach(c => {
                        cy.contains('.card-username', `${c.last_name}, ${c.first_name}`).should('have.attr', 'href', c.orcid)
                    })
            })
        }

        // Checks Invenio, DataCite and the details page against one expected state.
        // Yields the DOI of the current version.
        const verifyAll = (expected) =>
            getAppIdFromUrl().then((app_id) =>
                getInvenioRecord(app_id).then((record) => {
                    const doi = record.pids.doi.identifier
                    verifyInvenioRecord(record.metadata, expected)
                    dataciteGet(doi).then((dc) => verifyDataciteRecord(dc, app_id, expected))
                    verifyAppDetails(app_id, doi, expected)
                    return cy.wrap(doi)
                })
            )

        // Runs on the app details page, which verifyAppDetails() leaves open.
        const verifyVersions = (doi_v1, doi_v2) => {
            cy.contains('.card', 'Versions').within(() => {
                cy.get('.row.g-2 > div').should('have.length', 2).then(($versions) => {
                    const dois = [...$versions].map((el) => {
                        const match = el.innerText.match(/https:\/\/doi\.org\/(\S+)/)
                        return match ? match[1].toLowerCase() : null
                    })
                    expect(dois[0], 'version 2 DOI').to.eq(doi_v2.toLowerCase())
                    expect(dois[1], 'version 1 DOI').to.eq(doi_v1.toLowerCase())
                })

                cy.get('.row.g-2 > div').eq(0)
                    .should('contain', 'Version 2:')
                    .find('.badge').should('have.text', 'current')
                cy.get('.row.g-2 > div').eq(1)
                    .should('contain', 'Version 1:')
                    .find('a').should('have.attr', 'href').and('match', /^\/records\//)
            })
        }

        // ---------------------------------------------------------------
        // Test
        // ---------------------------------------------------------------
        cy.logf("Delete the app left from a previous run", Cypress.currentTest)
        deleteAppIfExists(app_name, project_name)

        if (createResources !== true) {
            cy.logf('Skipped because create_resources is not true', Cypress.currentTest)
            return
        }

        cy.logf("Step 1: create the app and verify", Cypress.currentTest)
        createApp(expected.afterCreate, 'public', submitAndWaitUntilRunning)
        verifyAll(expected.afterCreate).then((doi_v1) => {

            cy.logf("Step 2: update the metadata and verify", Cypress.currentTest)
            updateMetadata()
            verifyAll(expected.afterUpdate)

            cy.logf("Step 3: change the image (creates a new version) and verify", Cypress.currentTest)
            changeImage(expected.afterImageChange.image, expected.afterImageChange.port)
            verifyAll(expected.afterImageChange).then((doi_v2) => verifyVersions(doi_v1, doi_v2))
        })
    })

    // ---------------------------------------------------------------
    // Draft app
    // ---------------------------------------------------------------
    // This test is based on Test case 117.
    // https://scilifelab.atlassian.net/wiki/spaces/AIportal/pages/4545970260/Test+case+117+Invenio+and+Serve+integration+test
    it("Verify app metadata synchronization between Serve and Invenio for draft app", { defaultCommandTimeout: defaultCmdTimeoutMs }, () => {
        const createResources = Cypress.env('create_resources')
        const expected = buildExpected()

        // Saving a draft redirects to the progress (or details) page of the app.
        const saveDraft = () => {
            cy.contains('button', /^(Save|Update) draft$/)
                .should('be.enabled')
                .click()
            cy.url({ timeout: longCmdTimeoutMs }).should('match', /\/apps\/(progress|details)\//)
        }

        const verifyEditForm = (expected) => {
            cy.get('#id_name').should('have.value', expected.name)
            cy.get('#id_description').should('have.value', expected.description)
            cy.get('#id_language').should('have.value', expected.language)
            cy.get('#id_image').should('have.value', expected.image)
            cy.get('#id_port').should('have.value', expected.port)
            cy.get('#id_source_code_url').should('have.value', expected.source_code_url)

            cy.get('#div_id_invenio_tags').within(() => {
                expected.keywords.forEach(k => cy.contains('.badge', k).should('exist'))
            })
            expected.creators.filter(c => !c.is_owner).forEach(c =>
                cy.contains('li[data-creator-index]', `${c.first_name} ${c.last_name}`).should('exist')
            )
            expected.funders.forEach(f => cy.contains(f.org).should('exist'))
            expected.publications.forEach(doi => cy.contains('#relatedPublicationsList', doi).should('exist'))
            expected.datasets.forEach(doi => cy.contains('#relatedDatasetsList', doi).should('exist'))
        }

        // Keep in sync with expected.afterUpdate
        const updateMetadata = (current) => {
            openAppMenu('Edit')
            verifyEditForm(current)
            addKeywords(keyword_three)
            removeCreator(creator_two)
            addFunders(funder_two)
            cy.get('#id_language').select('eng')
            addPublications(publication_doi_two)
            removeDataset(dataset_doi)
            saveDraft()
        }

        const deleteAppFromProject = () => {
            openProject()
            cy.contains('tr', app_name).find('i.ellipsis.vertical.icon').click()
            cy.contains('tr', app_name).find('a.confirm-delete').click()
            cy.contains('button', 'Delete').should('be.visible').click()
            cy.contains('tr', app_name).should('not.exist')
        }

        // Yields the record that matches the user's search and satisfies the predicate.
        const waitForInvenioRecord = (app_id, predicate, retries = 12) =>
            invenioRequest(`api/user/records?q="scilifelab-serve:${app_id}"&sort=newest`).then(({ body }) => {
                const record = body.hits.hits.find(h => h.metadata.title === app_name)
                if (record && predicate(record)) {
                    return record
                }
                if (retries <= 0) {
                    throw new Error(`Invenio record for app ${app_id} did not reach the expected state`)
                }
                cy.wait(5000)
                return waitForInvenioRecord(app_id, predicate, retries - 1)
            })

        const verifyInvenioDraftDeleted = (record_id) =>
            invenioRequest(`api/records/${record_id}/draft`, { failOnStatusCode: false })
                .its('status').should('be.oneOf', [404, 410])

        const isExpectedState = (md, expected) =>
            md.creators.length === expected.creators.length &&
            md.languages.some(l => l.id === expected.language) &&
            expected.keywords.every(k => md.subjects.some(s => s.subject === k))

        // Yields the Invenio record id of the draft.
        const verifyAllDraft = (expected) =>
            getAppIdFromUrl().then((app_id) =>
                waitForInvenioRecord(app_id, (record) => isExpectedState(record.metadata, expected)).then((record) => {
                    expect(record.is_published, 'Invenio record should be a draft').to.eq(false)
                    expect(record.pids.doi.identifier, 'reserved DOI').to.match(/^10\./)
                    verifyInvenioRecord(record.metadata, expected)
                    return cy.wrap(record.id)
                })
            )

        const verifyProjectRow = (expected) => {
            openProject()
            cy.contains('tr', expected.name).within(() => {
                cy.get('[data-cy="appstatus"]')
                    .should('have.attr', 'data-app-action', 'Draft')
                    .and('contain', 'Draft')
                cy.get('[data-cy="app-permission"]').should('contain', 'Project')
            })
        }

        const verifyDeleteEnabled = () => {
            openProject()
            cy.contains('tr', app_name).find('i.ellipsis.vertical.icon').click()
            cy.contains('tr', app_name).find('a.confirm-delete')
                .should('be.visible')
                .and('not.have.class', 'disabled')
        }

        const verifyTagsInProject = (expected) => {
            openProject()
            cy.contains('tr', expected.name).find('.tag-name').then(($tags) => {
                const shown = [...$tags].map(t => t.textContent.trim())
                expect(shown).to.include.members(expected.keywords)
            })
        }

        // ---------------------------------------------------------------
        // Test
        // ---------------------------------------------------------------
        cy.logf("Delete the app left from a previous run", Cypress.currentTest)
        deleteAppIfExists(app_name, project_name)

        if (createResources !== true) {
            cy.logf('Skipped because create_resources is not true', Cypress.currentTest)
            return
        }

        cy.logf("Part 1: create the draft app and verify", Cypress.currentTest)
        createApp(expected.afterCreate, 'project', saveDraft)
        verifyProjectRow(expected.afterCreate)
        openAppMenu("Details")
        verifyAllDraft(expected.afterCreate).then((draft_id) => {

            cy.logf("Part 2: edit the draft and verify", Cypress.currentTest)
            verifyDeleteEnabled()
            updateMetadata(expected.afterCreate)
            verifyTagsInProject(expected.afterUpdate)
            openAppMenu("Details")
            verifyAllDraft(expected.afterUpdate).then((updated_id) => {
                expect(updated_id, 'the existing draft was updated').to.eq(draft_id)
            })

            cy.logf("Part 3: delete the draft app and verify", Cypress.currentTest)
            deleteAppFromProject()
            verifyInvenioDraftDeleted(draft_id)
        })
    })

    after(() => {
        if (Cypress.env('manage_test_data_via_django_endpoint_views') === true) {
            cy.log("Cleaning up test data via Django endpoint")
            cy.cleanupTestProject(TEST_USER_DATA, TEST_PROJECT_DATA)
            cy.cleanupTestUser(TEST_USER_DATA)
            cy.cleanupTestUser(TEST_SUPERUSER_DATA)
        }

        cy.logf("End after() hook", Cypress.currentTest)
    })
})
