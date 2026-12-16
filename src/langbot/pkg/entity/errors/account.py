from __future__ import annotations


class AccountEmailMismatchError(Exception):
    def __str__(self) -> str:
        return 'Account email mismatch'


class SpaceAccountNotRegisteredError(AccountEmailMismatchError):
    code = 'space_account_not_registered'

    def __str__(self) -> str:
        return 'No Account is registered for this Space email'


class SpaceAccountBindingRequiredError(AccountEmailMismatchError):
    code = 'space_account_binding_required'

    def __str__(self) -> str:
        return 'This local account must bind a 公安监管智能体 Account from Account settings before 公安监管智能体 Account login'


class SpaceDedicatedMemberRequiredError(AccountEmailMismatchError):
    """A dedicated Cloud instance rejected a Space account that is not a member."""

    code = 'space_dedicated_member_required'

    def __str__(self) -> str:
        return 'This 公安监管智能体 Account is not a member of this instance'
