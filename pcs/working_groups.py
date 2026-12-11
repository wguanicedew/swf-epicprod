"""The ePIC physics working groups, one list for every surface that names
them: the request form's PWG choice and the convener role granted on the
User admin page (swf-monitor docs/AUTHORITY.md, The roles)."""

# The official ePIC physics working groups
# (https://www.epic-eic.org/physics/pwgs.html): the name, with the common
# acronym in parentheses where one exists. The option string is also the
# stored requestor value.
PWG_OPTIONS = (
    'Inclusive',
    'Semi-Inclusive',
    'Exclusive, Diffraction and Tagging (EDT)',
    'Jets and Heavy Flavour',
    'Beyond Standard Model and Electroweak (BSM & EW)',
)

# The codes the campaign request sheet wrote for the working groups in its
# "DSC or PWG" column (the requestor of every request the 26.07 sheet
# import made), read as the working group they name. The sheet's other
# codes (TRACKING) are detector groups, not PWGs.
PWG_SHEET_CODES = {
    'INCLUSIVE': 'Inclusive',
    'SEMI_INCLUSIVE': 'Semi-Inclusive',
    'EDT': 'Exclusive, Diffraction and Tagging (EDT)',
    'JETS_HF': 'Jets and Heavy Flavour',
}


def pwg_short(name):
    """A working group's short name for lists: the acronym in parentheses
    where its name carries one (BSM & EW, EDT), otherwise the name."""
    if name.endswith(')') and ' (' in name:
        return name[name.rindex(' (') + 2:-1]
    return name


def requestor_pwg(requestor):
    """The working group a request's requestor value names, or ''."""
    if requestor in PWG_OPTIONS:
        return requestor
    return PWG_SHEET_CODES.get(requestor or '', '')
