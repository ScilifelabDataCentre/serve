from crispy_forms.layout import HTML, Div, Field, Layout, Submit
from django import forms

from apps.forms.base import AppBaseForm
from apps.forms.mixins import VolumeMixin
from apps.models import FilemanagerInstance, VolumeInstance

__all__ = ["FilemanagerForm"]


class FilemanagerForm(VolumeMixin, AppBaseForm):
    volume = forms.ModelMultipleChoiceField(queryset=VolumeInstance.objects.none(), required=False)

    def _setup_form_fields(self):
        super()._setup_form_fields()
        self._set_up_volume_field()

    def _setup_form_helper(self):
        super()._setup_form_helper()

        self.footer = Div(
            self._cancel_action(),
            Submit("submit", "Activate", css_class="btn-profile text-dark"),
            css_class="card-footer d-flex justify-content-end",
        )
        body = Div(
            Div(
                HTML("""<p>You are about to activate file manager on SciLifeLab Serve.
                    You can use it to upload or download files to a volume associated with this project.
                    This service will be active for 24 hours and automatically terminated afterwards.
                    The uploaded files will stay on the volume even after this service has been terminated.</p>
                    <p>Keep in mind that data on project volumes is not backed up, so we cannot restore it from
                    backups in case the data gets lost or corrupt because of a user action or an issue on our 
                    end, so make sure to have the primary copy of your data elsewhere.</p>
                    <p>For more information, <a href="https://serve.scilifelab.se/docs/files/">see our documentation 
                    page on file management</a>.</p>
                    """),
                HTML("<p>Click 'Activate' to activate file manager</p>"),
                css_class="p-3 my-3",
            ),
            Field("name", type="hidden"),
            Field("access", type="hidden"),
            Field("flavor", type="hidden"),
            self._set_up_volume_helper(),
            css_class="card-body",
        )

        self.fields["name"].initial = "File Manager"
        self.initial["access"] = "project"
        self.fields["access"].initial = "project"
        self.helper.layout = Layout(body, self.footer)

    class Meta:
        model = FilemanagerInstance
        fields = ["name", "access", "flavor", "volume"]
