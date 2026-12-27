# Changelog

aamio-sign, the add-on. Dates are the day the version was committed. It is
tagged on release, and the two are the same day. Every entry says what changed
for somebody using it.

## 0.1.0 - 2026-12-27

- First release, for the Python client. `keygen` makes a publisher key in a home and the public key list to put on the
  publisher's website, `create` signs a file or a web page, and `verify` checks one against the list on the website or
  one you already have. `aamio_addon_sign_verify` checks a signature over MCP, and only the command line can sign.
- When the answer is no, it says why. The exit code is 3 for another content or another name, 4 when there is no
  signature or no key list, and 5 when the website does not answer.
- `--report` writes a page that lets a reader check their own copy in the browser, and `--verifyum` asks Verifyum for a
  proof of when the signature existed.
