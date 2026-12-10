import json
import secrets
import uuid
from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.views import PasswordChangeView
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseForbidden, JsonResponse
from django.http.response import HttpResponseRedirect
from django.shortcuts import HttpResponse, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_protect
from django.views.generic import CreateView, TemplateView

from common.management.manage_test_data import TestDataManager
from studio.utils import get_logger

from .forms import (
    EMAIL_ALLOW_REGEX,
    ChangePasswordForm,
    ProfileEditForm,
    ProfileForm,
    RequestNewVerificationForm,
    SignUpForm,
    TokenVerificationForm,
    UserEditForm,
    UserForm,
)
from .models import EmailVerificationTable, UserProfile
from .orcid_utils import (
    exchange_code_for_token,
    get_authorization_url,
    is_orcid_configured,
)
from .tasks import send_email_task, send_verification_email_task

logger = get_logger(__name__)


# Create your views here.
class HomeView(TemplateView):
    template_name = "common/landing.html"


class RegistrationCompleteView(TemplateView):
    template_name = "registration/registration_complete.html"


# Sign Up View
class SignUpView(CreateView):
    """
    View for user registration

    This view uses two forms: UserForm and ProfileForm together, and due to that it's a bit complicated.
    See SS-507 for more information.

    From technical perspective, it relies on django calling ``form_valid`` to validate form first.
    If the form is valid, it will save the form and redirect to ``success`` page.

    If the form is invalid, it will call ``custom_form_invalid`` to render the form again with errors.

    But if there are any errors with UserForm it will call ``form_invalid`` first.
    """

    template_name = "registration/signup.html"
    form_class = UserForm

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if "profile_form" not in context:
            context["profile_form"] = ProfileForm(self.request.POST or None)
        context["email_allow_regex"] = EMAIL_ALLOW_REGEX.pattern

        # Pass departments list for the datalist
        with open(settings.STATICFILES_DIRS[0] + "/common/departments.json") as f:
            context["departments"] = json.load(f).get("departments", [])
        return context

    # Transaction decorator is needed for form_.save() to work properly
    @transaction.atomic
    def form_valid(self, form):
        context = self.get_context_data()
        profile_form = context["profile_form"]
        form_ = SignUpForm(user=form, profile=profile_form)
        if form_.is_valid():
            # If the email is unique, save the form
            if form_.user.is_unique_email():
                form_.save()
            # Otherwise, we will see in the logs that the email is not unique, but users will not see this.
            # See SS-920 for more information.
            redirect_name = "login"
            if settings.INACTIVE_USERS:
                messages.success(
                    self.request,
                    (
                        "Please check your email for a verification link."
                        " If you don’t see it, perhaps you already have an account on our service, "
                        "try the forgot password route linked below."
                        " Otherwise contact us at serve@scilifelab.se."
                    ),
                )
            else:
                messages.success(self.request, "Account created successfully!")
            return HttpResponseRedirect(reverse_lazy(redirect_name))
        else:
            return self.custom_form_invalid(form, profile_form)

    def custom_form_invalid(self, user_form, profile_form):
        # Both user_form and profile_form are form instances with their current state.
        context = self.get_context_data()
        context["form"] = user_form  # The user form with its current state and errors.
        context["profile_form"] = profile_form  # The profile form with its current state and errors.

        # Preserve affiliations-data from POST for re-rendering
        if self.request.method == "POST" and "affiliations-data" in self.request.POST:
            context["affiliations_data"] = self.request.POST.get("affiliations-data")

        return self.render_to_response(context)

    def form_invalid(self, form):
        # Just in case this gets called, redirect it to the custom handler.
        # 'form' here will be a UserForm instance.
        profile_form = self.get_context_data().get("profile_form")
        return self.custom_form_invalid(form, profile_form)


class VerifyView(TemplateView):
    form_class = TokenVerificationForm
    template_name = "registration/verify.html"

    def get(self, request, *args, **kwargs):
        token = request.GET.get("token")
        form = self.form_class(initial={"token": token})
        return render(request, self.template_name, {"form": form})

    def post(self, request, *args, **kwargs):
        form = self.form_class(request.POST)
        if form.is_valid():
            try:
                email_verification_table = EmailVerificationTable.objects.get(token=form.cleaned_data["token"])
                user = email_verification_table.user

                # If user is approved, it means that the user is affiliated with the university
                # and we can activate the account right away.
                if user.userprofile.is_approved:
                    user.is_active = True
                    user.save()
                    messages.success(
                        request, "Email verified successfully! You can now log in and use ScilLifeLab Serve."
                    )
                else:
                    # If user is not approved, we send an email to the admin to approve the account.
                    send_email_task(
                        "User has verified their email address.",
                        (
                            f"The reason for creating an account: {user.userprofile.why_account_needed} \n"
                            f"Please go to the admin page to activate account for {user.email}"
                        ),
                        [settings.ADMIN_EMAIL],
                    )
                    messages.success(
                        request,
                        (
                            "Email verified successfully. "
                            "Your registration information needs to be reviewed and approved "
                            "before you can log in and use SciLifeLab Serve. "
                            "You will receive a confirmation email when your account is approved."
                        ),
                    )

                email_verification_table.delete()
                return redirect("login")
            except EmailVerificationTable.DoesNotExist:
                messages.error(request, "Invalid token!")
                return redirect("portal:home")
        return render(request, self.template_name, {"form": form})


class VerificationTokenResetView(TemplateView):
    template_name = "registration/verification_token_reset.html"
    form_class = RequestNewVerificationForm

    def get(self, request, *args, **kwargs):
        form = self.form_class()
        return render(request, self.template_name, {"form": form})

    @staticmethod
    def reset_token(email: str):
        try:
            user: User = User.objects.get(email=email)
            token = str(uuid.uuid4())
            try:
                verify_table = user.emailverificationtable
            except ObjectDoesNotExist:
                logger.warning(
                    "User tried to get a new verification token even though email %s already verified.", email
                )
                return
            verify_table.token = token
            verify_table.date_created = timezone.now()
            verify_table.save()
            send_verification_email_task(email, token)
        except User.DoesNotExist:
            logger.warning("Can not find user with email: %s", email)

    def post(self, request, *args, **kwargs):
        email = request.POST.get("email")
        self.reset_token(email)
        return render(request, "registration/verification_token_reset_done.html")


@method_decorator(login_required, name="dispatch")
class EditProfileView(TemplateView):
    template_name = "user/profile_edit_form.html"

    profile_edit_form_class = ProfileEditForm
    user_edit_form_class = UserEditForm

    def get_user_profile_info(self, request):
        # Get the user profile from database
        try:
            # Note that not all users have a user profile object
            # such as the admin superuser
            user_profile = UserProfile.objects.get(user_id=request.user.id)
        except ObjectDoesNotExist as e:
            logger.error(str(e), exc_info=True)
            user_profile = UserProfile(user=request.user)
        except Exception as e:
            logger.error(str(e), exc_info=True)
            user_profile = UserProfile(user=request.user)

        return user_profile

    def get(self, request, *args, **kwargs):
        if request.user.email in ["admin@serve.scilifelab.se", "event_user@serve.scilifelab.se"]:
            return render(request, "user/admin_profile_edit_disabled.html")

        user_profile_data = self.get_user_profile_info(request)

        # Serialize existing affiliations for the template's hidden input
        affiliations_json = json.dumps(user_profile_data.get_affiliations())

        profile_edit_form = self.profile_edit_form_class()

        user_edit_form = self.user_edit_form_class(
            initial={
                "email": user_profile_data.user.email,
                "first_name": user_profile_data.user.first_name,
                "last_name": user_profile_data.user.last_name,
            }
        )

        with open(settings.STATICFILES_DIRS[0] + "/common/departments.json") as f:
            departments = json.load(f).get("departments", [])

        return render(
            request,
            self.template_name,
            {
                "form": user_edit_form,
                "profile_form": profile_edit_form,
                "affiliations_data": affiliations_json,
                "departments": departments,
                "orcid_configured": is_orcid_configured(),
                "orcid_id": getattr(user_profile_data, "orcid_id", ""),
            },
        )

    def post(self, request, *args, **kwargs):
        user_profile_data = self.get_user_profile_info(request)

        user_form_details = self.user_edit_form_class(
            request.POST,
            instance=request.user,
            initial={"email": user_profile_data.user.email},
        )

        profile_form_details = self.profile_edit_form_class(
            request.POST,
            instance=user_profile_data,
        )

        # --- Parse affiliations-data from hidden field ---
        affiliations_data_str = request.POST.get("affiliations-data", "")
        affiliations_list = []
        affiliations_error = None

        if affiliations_data_str:
            try:
                affiliations_list = json.loads(affiliations_data_str)
            except json.JSONDecodeError as e:
                logger.debug(f"JSONDecodeError parsing affiliations-data: {e}")

        # Ensure list format and filter empty entries
        if not isinstance(affiliations_list, list):
            affiliations_list = []
        affiliations_list = [aff for aff in affiliations_list if isinstance(aff, dict) and aff.get("title", "").strip()]

        # Validate: at least one affiliation
        if not affiliations_list:
            affiliations_error = "At least one affiliation is required."

        # ROR validation is SOFT — no error for missing/invalid ror_id

        is_valid = user_form_details.is_valid() and profile_form_details.is_valid() and not affiliations_error

        if is_valid:
            try:
                with transaction.atomic():
                    user_form_details.save()

                    # Save affiliations to profile
                    user_profile_data.affiliations = affiliations_list

                    profile_form_details.save()

            except Exception as e:
                return HttpResponse("Error updating records: " + str(e))

            return render(
                request,
                "user/profile.html",
                {
                    "user_profile": self.get_user_profile_info(request),
                    "orcid_id": getattr(self.get_user_profile_info(request), "orcid_id", ""),
                },
            )
        else:
            if not user_form_details.is_valid():
                logger.error("Edit user error: " + str(user_form_details.errors))
            if not profile_form_details.is_valid():
                logger.error("Edit profile error: " + str(profile_form_details.errors))

            with open(settings.STATICFILES_DIRS[0] + "/common/departments.json") as f:
                departments = json.load(f).get("departments", [])

            context = {
                "form": user_form_details,
                "profile_form": profile_form_details,
                "affiliations_data": affiliations_data_str,  # Preserve for re-rendering
                "affiliations_error": affiliations_error,  # Pass error to template
                "departments": departments,
                "orcid_configured": is_orcid_configured(),
                "orcid_id": getattr(user_profile_data, "orcid_id", ""),
            }

            with open(settings.STATICFILES_DIRS[0] + "/common/departments.json") as f:
                context["departments"] = json.load(f).get("departments", [])

            return render(request, self.template_name, context)


@method_decorator(login_required, name="dispatch")
class ChangePasswordView(PasswordChangeView):
    form_class = ChangePasswordForm
    template_name = "registration/password_change_form.html"


class PopulateTestUserView(View):
    @method_decorator(csrf_protect)
    def post(self, request):
        """Secure endpoint for test superuser creation with validation and error handling"""
        # production guard and secret validation
        if not settings.DEBUG:
            logger.warning("Production access attempt to test endpoint")
            return HttpResponseForbidden("Test functionality disabled in production")

        try:
            body = json.loads(request.body)
            required_keys = {"user_data"}
            if not required_keys.issubset(body):
                missing = required_keys - body.keys()
                raise ValueError(f"Missing required data: {missing}")

            manager = TestDataManager(user_data=body["user_data"])

            _ = manager.create_user()

            return JsonResponse({"success": True, "user": body["user_data"]["username"]})

        except json.JSONDecodeError:
            logger.error("Invalid JSON payload")
            return JsonResponse({"error": "Invalid JSON format"}, status=400)

        except Exception as e:
            logger.error(f"Test user creation failed: {e}")
            return JsonResponse({"error": str(e)}, status=500)


class PopulateTestSuperUserView(View):
    @method_decorator(csrf_protect)
    def post(self, request):
        """Secure endpoint for test superuser creation with validation and error handling"""
        # production guard
        if not settings.DEBUG:
            logger.warning("Production access attempt to test endpoint")
            return HttpResponseForbidden("Test functionality disabled in production")

        try:
            body = json.loads(request.body)
            required_keys = {"user_data"}
            if not required_keys.issubset(body):
                missing = required_keys - body.keys()
                raise ValueError(f"Missing required data: {missing}")

            manager = TestDataManager(user_data=body["user_data"])

            _ = manager.create_superuser()

            return JsonResponse({"success": True, "superuser": body["user_data"]["username"]})

        except json.JSONDecodeError:
            logger.error("Invalid JSON payload")
            return JsonResponse({"error": "Invalid JSON format"}, status=400)

        except Exception as e:
            logger.error(f"Test superuser creation failed: {e}")
            return JsonResponse({"error": str(e)}, status=500)


class PopulateTestPrivilegedUserView(View):
    @method_decorator(csrf_protect)
    def post(self, request):
        """Secure endpoint for test privileged user creation with validation and error handling"""
        # production guard
        if not settings.DEBUG:
            logger.warning("Production access attempt to test endpoint")
            return HttpResponseForbidden("Test functionality disabled in production")

        try:
            body = json.loads(request.body)
            required_keys = {"user_data"}
            if not required_keys.issubset(body):
                missing = required_keys - body.keys()
                raise ValueError(f"Missing required data: {missing}")

            manager = TestDataManager(user_data=body["user_data"])

            _ = manager.create_privileged_user()

            return JsonResponse({"success": True, "privileged_user": body["user_data"]["username"]})

        except json.JSONDecodeError:
            logger.error("Invalid JSON payload")
            return JsonResponse({"error": "Invalid JSON format"}, status=400)

        except Exception as e:
            logger.error(f"Test privileged user creation failed: {e}")
            return JsonResponse({"error": str(e)}, status=500)


class CleanupTestUserView(View):
    @method_decorator(csrf_protect)
    def post(self, request):
        """Secure endpoint for test user deletion with validation and error handling"""
        # production guard
        if not settings.DEBUG:
            logger.warning("Production access attempt to test endpoint")
            return HttpResponseForbidden("Test functionality disabled in production")

        try:
            body = json.loads(request.body)
            required_keys = {"user_data"}
            if not required_keys.issubset(body):
                missing = required_keys - body.keys()
                raise ValueError(f"Missing required data: {missing}")

            manager = TestDataManager(user_data=body["user_data"])

            count = manager.delete_user()

            return JsonResponse({"success": True, "user": body["user_data"]["username"], "users deleted": count})

        except json.JSONDecodeError:
            logger.error("Invalid JSON payload")
            return JsonResponse({"error": "Invalid JSON format"}, status=400)

        except Exception as e:
            logger.error(f"Test user deletion failed: {e}")
            return JsonResponse({"error": str(e)}, status=500)


class PopulateTestProjectView(View):
    @method_decorator(csrf_protect)
    def post(self, request):
        """Secure endpoint for test project deletion with validation and error handling"""
        # production guard
        if not settings.DEBUG:
            logger.warning("Production access attempt to test endpoint")
            return HttpResponseForbidden("Test functionality disabled in production")

        try:
            body = json.loads(request.body)
            required_keys = {"user_data", "project_data"}
            if not required_keys.issubset(body):
                missing = required_keys - body.keys()
                raise ValueError(f"Missing required data: {missing}")

            manager = TestDataManager(
                user_data=body["user_data"],
                project_data=body["project_data"],
            )

            project = manager.create_project()

            return JsonResponse({"success": True, "user": body["user_data"]["username"], "project": project.name})

        except json.JSONDecodeError:
            logger.error("Invalid JSON payload")
            return JsonResponse({"error": "Invalid JSON format"}, status=400)

        except Exception as e:
            logger.error(f"Test project creation failed: {e}")
            return JsonResponse({"error": str(e)}, status=500)


class CleanupTestProjectView(View):
    @method_decorator(csrf_protect)
    def post(self, request):
        """Secure endpoint for test project deletion with validation and error handling"""
        # production guard
        if not settings.DEBUG:
            logger.warning("Production access attempt to test endpoint")
            return HttpResponseForbidden("Test functionality disabled in production")

        try:
            body = json.loads(request.body)
            required_keys = {"user_data", "project_data"}
            if not required_keys.issubset(body):
                missing = required_keys - body.keys()
                raise ValueError(f"Missing required data: {missing}")

            manager = TestDataManager(
                user_data=body["user_data"],
                project_data=body["project_data"],
            )

            count = manager.delete_project()

            return JsonResponse({"success": True, "user": body["user_data"]["username"], "projects deleted": count})

        except json.JSONDecodeError:
            logger.error("Invalid JSON payload")
            return JsonResponse({"error": "Invalid JSON format"}, status=400)

        except Exception as e:
            logger.error(f"Test project deletion failed: {e}")
            return JsonResponse({"error": str(e)}, status=500)


class CleanupAllTestProjectsView(View):
    @method_decorator(csrf_protect)
    def post(self, request):
        """Secure endpoint for all test projects deletion with validation and error handling"""
        # production guard
        if not settings.DEBUG:
            logger.warning("Production access attempt to test endpoint")
            return HttpResponseForbidden("Test functionality disabled in production")

        try:
            body = json.loads(request.body)
            required_keys = {"user_data"}
            if not required_keys.issubset(body):
                missing = required_keys - body.keys()
                raise ValueError(f"Missing required data: {missing}")

            manager = TestDataManager(user_data=body["user_data"])

            count = manager.delete_all_projects()

            return JsonResponse({"success": True, "user": body["user_data"]["username"], "projects deleted": count})

        except json.JSONDecodeError:
            logger.error("Invalid JSON payload")
            return JsonResponse({"error": "Invalid JSON format"}, status=400)

        except Exception as e:
            logger.error(f"Test all projects deletion failed: {e}")
            return JsonResponse({"error": str(e)}, status=500)


class PopulateTestAppView(View):
    @method_decorator(csrf_protect)
    def post(self, request):
        """Secure endpoint for test app creation with validation and error handling"""
        # production guard
        if not settings.DEBUG:
            logger.warning("Production access attempt to test endpoint")
            return HttpResponseForbidden("Test functionality disabled in production")

        try:
            body = json.loads(request.body)
            required_keys = {"user_data", "project_data", "app_data"}
            if not required_keys.issubset(body):
                missing = required_keys - body.keys()
                raise ValueError(f"Missing required data: {missing}")

            manager = TestDataManager(
                user_data=body["user_data"], project_data=body["project_data"], app_data=body["app_data"]
            )

            status = manager.create_app()

            return JsonResponse(
                {
                    "success": status,
                    "app": body["app_data"]["name"],
                    "user": body["user_data"]["username"],
                    "project": body["project_data"]["project_name"],
                }
            )

        except json.JSONDecodeError:
            logger.error("Invalid JSON payload")
            return JsonResponse({"error": "Invalid JSON format"}, status=400)

        except Exception as e:
            logger.error(f"Test app creation failed: {e}")
            return JsonResponse({"error": str(e)}, status=500)


class RORAutocompleteView(View):
    """API endpoint to search ROR for organizations"""

    def get(self, request):
        query = request.GET.get("query", "").strip()

        if len(query) < 2:
            return JsonResponse({"results": []})

        try:
            # Call ROR API
            response = requests.get("https://api.ror.org/organizations", params={"query": query}, timeout=5)
            response.raise_for_status()
            data = response.json()

            # Format results
            results = []
            for item in data.get("items", [])[:10]:  # Limit to 10 results
                ror_id = item.get("id", "")

                # Extract the organization title from names array
                title = ""
                for name in item.get("names", []):
                    if "ror_display" in name.get("types", []):
                        title = name.get("value", "")
                        break

                # If no ror_display found, use the first name
                if not title and item.get("names"):
                    title = item["names"][0].get("value", "")

                if ror_id and title:
                    results.append({"title": title, "ror_id": ror_id})

            return JsonResponse({"results": results})

        except Exception as e:
            logger.error(f"ROR API error: {e}")
            return JsonResponse({"results": [], "error": str(e)}, status=500)


class OrcidSearchView(View):
    """API endpoint to search ORCID registry for people"""

    def get(self, request):
        query = request.GET.get("query", "").strip()

        if len(query) < 2:
            return JsonResponse({"results": []})

        try:
            # ORCID API endpoint for searching
            headers = {
                "Accept": "application/json",
            }

            # Use simple search query - let ORCID handle the parsing
            params = {"q": query, "rows": 10, "start": 0}  # Simple query that ORCID can handle naturally

            response = requests.get("https://pub.orcid.org/v3.0/search", params=params, headers=headers, timeout=5)
            response.raise_for_status()
            data = response.json()

            # Collect the matched ORCID ids, preserving ORCID's ranking order.
            orcid_ids = [result.get("orcid-identifier", {}).get("path", "") for result in data.get("result", [])]
            orcid_ids = [orcid_id for orcid_id in orcid_ids if orcid_id]

            # Fetch each result's ORCID lookups concurrently so the request
            # isn't pinned for the sum of sequential calls. map preserves order.
            results = []
            if orcid_ids:
                with ThreadPoolExecutor(max_workers=min(len(orcid_ids), 10)) as executor:
                    person_results = list(executor.map(self._get_orcid_person_details, orcid_ids))

                for orcid_id, person_data in zip(orcid_ids, person_results):
                    if person_data:
                        results.append(person_data)
                    else:
                        # Fallback if person details can't be fetched
                        results.append(
                            {
                                "display_name": f"ORCID User ({orcid_id})",
                                "given_name": "",
                                "family_name": "",
                                "orcid": f"https://orcid.org/{orcid_id}",
                                "orcid_id": orcid_id,
                                "affiliation": "",
                            }
                        )

            return JsonResponse({"results": results})

        except Exception as e:
            logger.error(f"ORCID API error: {e}")
            return JsonResponse({"results": [], "error": str(e)}, status=500)

    def _get_orcid_person_details(self, orcid_id):
        """Fetch detailed person information from ORCID API."""
        try:
            headers = {
                "Accept": "application/json",
            }

            # Get person details from ORCID
            person_url = f"https://pub.orcid.org/v3.0/{orcid_id}/person"
            response = requests.get(person_url, headers=headers, timeout=5)
            response.raise_for_status()
            person_data = response.json()

            # Extract name information
            name_data = person_data.get("name", {})

            given_name = ""
            family_name = ""
            display_name = f"ORCID User ({orcid_id})"  # Fallback display name

            if name_data:
                # Get given names (first names)
                given_names = name_data.get("given-names", {})
                if given_names and given_names.get("value"):
                    given_name = given_names["value"]

                # Get family name (last name)
                family_name_data = name_data.get("family-name", {})
                if family_name_data and family_name_data.get("value"):
                    family_name = family_name_data["value"]

                # Create display name from actual names
                if given_name or family_name:
                    display_name = f"{given_name} {family_name}".strip()
                    if display_name:
                        display_name = f"{display_name} ({orcid_id})"

            # Get latest employment with identifiers
            affiliation = ""
            try:
                emp_response = requests.get(
                    f"https://pub.orcid.org/v3.0/{orcid_id}/employments", headers=headers, timeout=5
                )
                if emp_response.status_code == 200:
                    emp_data = emp_response.json()
                    for group in emp_data.get("affiliation-group", []):
                        for summary in group.get("summaries", []):
                            emp = summary.get("employment-summary", {})
                            if not emp.get("end-date"):  # Current employment
                                org = emp.get("organization", {})
                                org_name = org.get("name", "")

                                # Check for organization identifiers (ROR, etc.)
                                org_identifiers = org.get("disambiguated-organization")
                                if org_name and org_identifiers:
                                    # Extract ROR or other identifiers
                                    identifier_type = org_identifiers.get("disambiguation-source")
                                    identifier_id = org_identifiers.get("disambiguated-organization-identifier")

                                    if identifier_type and identifier_id:
                                        # Strip URL prefix to get just the ID
                                        if identifier_type.lower() == "ror":
                                            identifier_id = identifier_id.replace("https://ror.org/", "")
                                        # Return structured affiliation with identifier
                                        affiliation = {
                                            "name": org_name,
                                            "identifier": identifier_id,
                                            "scheme": (
                                                identifier_type.upper()
                                                if identifier_type.lower() == "ror"
                                                else identifier_type
                                            ),
                                        }
                                    else:
                                        affiliation = org_name
                                else:
                                    affiliation = org_name
                                break
                        if affiliation:
                            break
            except Exception as e:
                logger.error(f"Error fetching ORCID employment details for {orcid_id}: {e}")

            return {
                "display_name": display_name,
                "given_name": given_name,
                "family_name": family_name,
                "orcid": f"https://orcid.org/{orcid_id}",
                "orcid_id": orcid_id,
                "affiliation": affiliation,
            }

        except Exception as e:
            logger.error(f"Error fetching ORCID person details for {orcid_id}: {e}")
            return None


class OrcidAuthorizeView(View):
    """Initiates the ORCID OAuth flow from the Profile Edit page."""

    @method_decorator(login_required)
    def get(self, request):
        if not is_orcid_configured():
            logger.error("ORCID integration is not configured.")
            return redirect("common:edit-profile")

        state = secrets.token_urlsafe(32)
        request.session["orcid_oauth_state"] = state

        authorization_url = get_authorization_url(state)
        return HttpResponseRedirect(authorization_url)


class OrcidCallbackView(View):
    """
    Handles the OAuth callback from ORCID.

    ORCID redirects here with ?code=...&state=...
    We exchange the code for a token + ORCID iD, save to the user's profile,
    and redirect back to the profile edit page.
    """

    @method_decorator(login_required)
    def get(self, request):
        # Validate state
        state = request.GET.get("state", "")
        expected_state = request.session.pop("orcid_oauth_state", "")
        if not state or state != expected_state:
            logger.error("ORCID authentication failed: invalid state parameter.")
            return redirect("common:edit-profile")

        # Check if user denied access
        error = request.GET.get("error")
        if error:
            error_desc = request.GET.get("error_description", "Unknown error")
            logger.warning(f"ORCID OAuth error: {error} - {error_desc}")
            messages.info(request, "ORCID connection was cancelled.")
            return redirect("common:edit-profile")

        # Exchange authorization code for token
        code = request.GET.get("code", "")
        if not code:
            logger.error("ORCID authentication failed: no authorization code received.")
            return redirect("common:edit-profile")

        token_data = exchange_code_for_token(code)
        logger.debug(
            "ORCID token response: %s",
            {k: v for k, v in (token_data or {}).items() if k not in ("access_token", "refresh_token")},
        )
        if not token_data or "orcid" not in token_data:
            messages.error(request, "Failed to authenticate with ORCID. Please try again.")
            return redirect("common:edit-profile")

        # Save ORCID iD (and tokens for future use) to user profile
        try:
            user_profile = UserProfile.objects.get(user=request.user)
            user_profile.orcid_id = token_data["orcid"]
            user_profile.orcid_access_token = token_data.get("access_token", "")
            user_profile.orcid_refresh_token = token_data.get("refresh_token", "")
            user_profile.orcid_token_scope = token_data.get("scope", "")
            user_profile.save(
                update_fields=["orcid_id", "orcid_access_token", "orcid_refresh_token", "orcid_token_scope"]
            )
            logger.info(
                "ORCID connected for user=%s | orcid_id=%s | name=%s | scope=%s | token_type=%s | expires_in=%s",
                request.user.email,
                token_data.get("orcid"),
                token_data.get("name", ""),
                token_data.get("scope", ""),
                token_data.get("token_type", ""),
                token_data.get("expires_in", ""),
            )
        except UserProfile.DoesNotExist:
            logger.error(f"UserProfile not found for user {request.user.email}")

        return redirect("common:edit-profile")


class OrcidDisconnectView(View):
    """Remove ORCID iD and tokens from user profile."""

    @method_decorator(login_required)
    def post(self, request):
        try:
            user_profile = UserProfile.objects.get(user=request.user)
            logger.info(
                "ORCID disconnected for user=%s | orcid_id=%s",
                request.user.email,
                user_profile.orcid_id,
            )
            user_profile.orcid_id = ""
            user_profile.orcid_access_token = ""
            user_profile.orcid_refresh_token = ""
            user_profile.orcid_token_scope = ""
            user_profile.save(
                update_fields=["orcid_id", "orcid_access_token", "orcid_refresh_token", "orcid_token_scope"]
            )
        except UserProfile.DoesNotExist:
            logger.error("User profile not found.")

        return redirect("common:edit-profile")
