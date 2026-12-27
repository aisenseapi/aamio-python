"""Why a request stopped: a status, a reason for programs, and a fix for people.

The status decides the exit code. The codes are those of aamio-domain-keys, so
one script can read both. A site that could not be read says nothing about a
signature, and a file without a signature has not failed a check.
"""

EXIT = {
    "invalid": 2,       # the request, a file, the signature or the key list cannot be used
    "mismatch": 3,      # it was checked, and the answer is no
    "no_signature": 4,  # nothing to check: no .jws here or at the site
    "no_key_list": 4,   # nothing to check against: the site has no key list
    "no_page": 4,       # nothing to check: the site has no such page
    "unreachable": 5,   # the site could not be read
}


class Refused(ValueError):
    def __init__(self, status, reason, error, fix, **facts):
        super().__init__(error)
        self.status = status
        self.reason = reason
        self.fix = fix
        self.facts = facts

    @property
    def exit_code(self):
        return EXIT[self.status]

    def answer(self):
        return dict({"status": self.status, "reason": self.reason, "error": str(self), "fix": self.fix}, **self.facts)


def invalid(reason, error, fix, **facts):
    return Refused("invalid", reason, error, fix, **facts)


def mismatch(reason, error, fix, **facts):
    return Refused("mismatch", reason, error, fix, **facts)
