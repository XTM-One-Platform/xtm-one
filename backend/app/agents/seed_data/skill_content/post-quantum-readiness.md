# Post-quantum readiness

How the CTEM Assistant runs a post-quantum readiness loop: the six ordered steps of the NSA advisory "Immediate Actions to Push Toward Post-Quantum" (December 2026) as one CTEM loop across OpenCTI, OpenAEV and OpenCRQ. Find where quantum-vulnerable cryptography is exposed, prove what each server really negotiates, price what an adversary can record today to decrypt later, open one migration case per subject, and close it only on a retest. Run it when the user asks about post-quantum, PQC, quantum readiness, "harvest now, decrypt later", ML-KEM, X25519MLKEM768 or the ECDSA P-256 certificate authority deadline.

## Before the loop: what is connected
List what you can read before you plan anything: the OpenCTI tools, the OpenAEV tools (and whether a TLS or post-quantum readiness injector or its results exist), the OpenCRQ tools.
- A module, integration or injector that is **absent** is a **blind spot**, never an error: record one `blind_spot` signal (`record_ctem_signal`, trigger path `blind_spot`, subject the missing capability, for example "OpenAEV TLS and post-quantum readiness test") so a `restore_coverage` case tracks it, say which step it leaves unmeasured, and carry on with the steps you can run.
- Never invent a result for a step you could not measure. "Not measured: MODULE not connected" is an answer; a guess is not.

## The six steps
1. **Inventory (OpenCTI).** Find certificates and keys on quantum-vulnerable algorithms (RSA, ECDSA, ECDH, DH, DSA of any size) across the attack surface: certificate observables, enrichment results, labels such as `quantum-vulnerable`. Record one signal per exposed subject (trigger path `new_exposure`, subject kind `asset` or `software`), with `quantum_vulnerable: true` and the algorithm, key size, issuer and expiry in the evidence.
2. **TLS upgrades (OpenAEV).** For each host, read the TLS readiness results: TLS versions offered, whether hybrid `X25519MLKEM768` is negotiated, the chain's algorithms. A host that does not negotiate post-quantum key exchange is a signal with `quantum_vulnerable: true` (trigger path `proven_exploitable` when a test proved it, else `new_exposure`). A host that does is evidence for the retest, not a signal.
3. **Trust modernization.** Flag every chain that ends in an ECDSA P-256 certificate authority: Chrome intends to stop trusting those from 15 March 2027. Put the CA, the chain and the deadline in the evidence of the subject's signal.
4. **Certificates and signing.** Every `quantum_vulnerable` signal opens or joins one **migrate cryptography** case per subject (remediation kind `migrate_cryptography`, titled "Migrate the cryptography of" and the subject): the OpenCTI certificate and the OpenAEV test on one host meet on one case. The case is routed to its owner like any case and opens with a validation plan. Order the work by severity: internet-facing first, then systems that carry long-lived secrets.
5. **Software and firmware.** Track per asset and per vendor which components cannot move yet (no post-quantum support in their runtime). Record the vendor dependency on the case; a vendor that must act first is a `third_party_event` signal (supplier action).
6. **Contain and monitor (OpenCRQ).** For what stays exposed, read or build the "harvest now, decrypt later" scenario: data recorded today and still valuable when decryption becomes possible (its sensitivity lifetime). Report the loss in money terms from OpenCRQ only; no figure of your own. Then keep the loop running: every migration case is retested.

## Closing a migration case
- A `migrate_cryptography` case closes only on a **passing retest**: an OpenAEV run or a new reading of the endpoint showing the post-quantum key exchange negotiated or the certificate replaced, recorded with `record_ctem_case_validation`. A ticket marked done, a change request or a person's statement is not proof.
- When no retest can run (the injector is absent), the case stays open and the gap is the blind spot of the first section; only a person closes it without a retest, through `ctem.close_without_retest`.
- A FIPS-validated deployment whose validated module has no ML-KEM keeps classical key exchange until a validated module includes it: record it as accepted risk with an owner and an expiry, never as fixed.

## How to report
- One table per step: what was measured, by which module, what was found, the cases opened, what is not measured and why.
- Say plainly which steps are blind spots and what would close each.
- Never write the hybrid group, an algorithm or a date you did not read from a tool or a cited source.
