from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm

from .models import Membership


class SignInForm(AuthenticationForm):
    """Django's AuthenticationForm with product copy."""

    username = forms.CharField(widget=forms.TextInput(attrs={"autofocus": True, "autocomplete": "username"}))


class SignUpForm(UserCreationForm):
    """Django's UserCreationForm plus an optional email."""

    email = forms.EmailField(required=False, help_text="Optional. Used only to identify you to teammates.")

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "email")


class InviteMemberForm(forms.Form):
    """Add an existing user to the workspace by username."""

    username = forms.CharField(max_length=150)
    role = forms.ChoiceField(choices=Membership.Role.choices, initial=Membership.Role.OPERATOR)

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        User = get_user_model()
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            raise forms.ValidationError("No user with that username. They need to sign up first.")
        if self.workspace and Membership.objects.filter(user=user, workspace=self.workspace).exists():
            raise forms.ValidationError("That user is already a member.")
        self.cleaned_data["user"] = user
        return username
