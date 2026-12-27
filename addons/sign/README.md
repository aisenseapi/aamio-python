# aamio-sign

Sign an add-on archive, a text file or a web page as its publisher. Whoever gets it can check which key signed it and that nothing has changed since. A separate option anchors the signature with Verifyum.

## Install

```sh
pip install aamio aamio-sign
aamio addon enable sign
aamio addon sign --help
```

It works with aamio 0.7.3 and later. Newer versions of aamio also have `aamio sign` and `aamio verify`, which are short for `aamio addon sign create` and `aamio addon sign verify`.

From a checkout of aamio-python, install it with `python -m pip install . ./addons/sign`.

## Publish

Sign in a home you keep for publishing. Put `--home DIR` before the command to choose it, and enable the add-on there.

```sh
aamio addon sign keygen
aamio addon sign create addon.zip
```

`keygen` makes a publisher key in the home and writes `aamio-signing-keys.json`, the list with the public half. Run it once. Upload the list as it is to `https://YOUR-DOMAIN/.well-known/aamio-signing-keys.json`. `create` writes `addon.zip.jws`, the signature, which you publish beside `addon.zip`.

The private key is in the home as `addons/sign/publisher.ed25519`, 32 bytes without encryption. Back it up. Keep the home away from source control, public folders and folders that are synced. On Windows the file has the permissions of its folder, so check who can open it. The add-on never asks for the key your agent writes with.

`aamio addon sign public` writes the list again.

### Change the key

A new publisher key needs a new home. Copy its entry into the `keys` of the list you publish, so that both keys are there. Take the old key out when nobody has to check the old releases any more. One list can hold up to 64 keys.

If somebody else has got hold of a key, take it out at once. A list without keys withdraws them all. People who check offline with a list they saved earlier do not notice, so tell them.

## Check a file

```sh
aamio addon sign allow publisher.example
aamio addon sign verify addon.zip --domain publisher.example
```

`allow` lets this home read the key list of that website. You do it once. Take the domain from your own records and never from the file or a message, since anyone can sign with a key on their own site. `verify` looks for `addon.zip.jws` beside the file, or takes the one you give with `--signature`.

With `--public FILE` you use a key list you already trust, and nothing is fetched. Add `--kid FINGERPRINT` to require one particular key. Get the fingerprint from the publisher in another way than the file.

| Exit | `status` | Meaning |
|---|---|---|
| 0 | `verified` | A key on the publisher's list signed exactly this content under this name |
| 2 | `invalid` | The request, a file, the signature or the key list cannot be used |
| 3 | `mismatch` | It was checked, and the answer is no |
| 4 | `no_signature`, `no_key_list` or `no_page` | There is nothing to check, or nothing to check it against |
| 5 | `unreachable` | The site did not answer. That says nothing about the signature |

Every answer apart from `verified` has a `reason` for programs and a `fix` for people. aamio itself also exits with 5 when the add-on could not run.

In a mismatch, `content_matches` says whether the content is the one that was signed. A copy your browser saved as `addon (1).zip` gives `name_differs`, and the fix is to rename it. An editor that changes the line endings of a text gives `content_differs`. The name is signed so that an old release cannot pass as a new one. The signature of an archive does not fit a copy that a store has packed again.

`verified` does not say that the content is true or safe to run.

### A report to pass on

`--report checked.html` writes a page with the result, if everything you asked for was verified. A reader can choose their own copy on it and have it checked in the browser, without sending it anywhere. The browser must support Ed25519. The report uses the key inside it, so open only reports from people you trust, and compare the fingerprint.

## Web pages

```sh
aamio addon sign create article.html --url https://publisher.example/article.html
aamio addon sign verify https://publisher.example/article.html --domain publisher.example
```

The exact address is signed together with the content, also what comes after a question mark. Never sign an address with a secret in it. Publish `article.html.jws` at the same address with `.jws` added to the path, before any question mark. For the front page of a site that is `/.jws`.

To check a copy you have saved, give the address it was signed for:

```sh
aamio addon sign verify article.html --url https://publisher.example/article.html --domain publisher.example
```

The signature covers the bytes the address answers with. Scripts, images and other files that the page fetches are not part of it. If the page changes for each visitor, sign its text as a file.

The add-on reads only the addresses you name, the signature beside them and the key list. It uses HTTPS on port 443, goes only to public addresses, follows no redirects and takes no compressed answers. A page can be 16 MiB and gets 60 seconds. A signature can be 16 KiB, a key list 64 KiB, and each gets 5 seconds.

## Proof of time with Verifyum

```sh
aamio addon sign create addon.zip --verifyum addon.private.json
aamio addon sign verify addon.zip --public aamio-signing-keys.json --verifyum addon.private.json
```

The first command signs the file and asks Verifyum to anchor the signature. It sends a commitment and a key for trying again to `https://api.verifyum.com/v2/anchor`. The file, its name, the signature and their hashes stay with you. The commitment becomes public and can be permanent. Verifyum sees when you ask.

`addon.private.json` is the receipt. Keep it. It holds the random number that ties this signature to the public proof, so give it only to someone who should be able to see that. A link to the proof does not show which file it is about. If you call it `addon.zip.jws.verifyum.json` and keep it beside the signature, Verifyum's own program finds it too.

- If the first command was interrupted, run it again with the same file and paths.
- `proof_pending` with exit 4 means that the proof is not final. Run the second command again in a minute. It only reads.
- `proof_unavailable` with exit 5 means that Verifyum did not answer.
- `proof_mismatch` with exit 3 means that the receipt belongs to another signature. Every other fault with the proof exits with 2.
- When it is final, the exit is 0 and `verifyum.block_time` is about when the block was made. The file may have been signed long before.

The add-on checks the proof against Verifyum's published service keys. It takes Verifyum's signed word for what is on the chain and does not ask Solana itself. `signature_verified` and `verifyum.status` are separate, so you can see which of them stopped the check. The report shows the link to the proof and leaves the receipt out.

## For an agent over MCP

Restart the local MCP server after you have enabled the add-on. It gets one tool, `aamio_addon_sign_verify`, which takes the publisher's `domain`, the file's `name`, the `signature`, and either the exact `text` or `sha256` and `size`. `kid` is optional. The tool reads only the key list, and only from websites this home has allowed. It opens no files, signs nothing and never contacts Verifyum. With `sha256` and `size` the answer is no better than the program that computed them.

## The format

The signature is a compact JWS ([RFC 7515](https://www.rfc-editor.org/rfc/rfc7515.html)) of at most 16384 characters.

- The header has exactly `typ`, which is `aamio-sign-v1+jws`, `alg`, which is `Ed25519` ([RFC 9864](https://www.rfc-editor.org/rfc/rfc9864.html)), and `kid`, the SHA-256 thumbprint of the key ([RFC 7638](https://www.rfc-editor.org/rfc/rfc7638.html)).
- The payload has exactly `kind`, `size`, `sha256` and a `name` or a `url`. `kind` is `file` or `url`. `sha256` is in lowercase hexadecimal, and `name` is in Unicode NFC.

The key list is a JWK Set ([RFC 7517](https://www.rfc-editor.org/rfc/rfc7517.html)). A reader finds the key by the thumbprint computed from `x`. It ignores members it does not know and passes over keys it cannot use, so the list can hold keys for other purposes too. `use`, `alg` and `key_ops` must allow the key to verify where they are given. A list that shows the private half of the signing key is refused. This list is for publishers. The keys your agents write with go in `/.well-known/aamio-keys.json`, which [Domain Keys](https://aamio.at/docs/domain-keys) reads.

The [.NET client](https://github.com/aisenseapi/aamio-dotnet) makes and checks the same signatures with `PublisherSignature`. Both are tested against `tests/sign_vectors.json`, and other clients can be too.

Run the tests with `python -m unittest discover -s addons/sign/tests`. They use keys made for the test and services that are made up.
