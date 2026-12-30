# Salesforce rule proof, 2026-12-30T23:08:33+00:00

Each row tries a save through the REST API **without** the allow-save header.

| Attempt | Object | Record | Org answered | Rule | Matched | As expected |
|---|---|---|---|---|---|---|
| duplicate account: same website, name + ' Inc' | Account | Dunsett Logistics Inc | DUPLICATES_DETECTED | CRM_Reconcile_Account_Duplicates | 001gK000027Z1avQAC, 001gK000027bqDuQAI | yes |
| duplicate account: no website, name + ', Inc.' | Account | Wynix Retail, Inc. | DUPLICATES_DETECTED | CRM_Reconcile_Account_Duplicates | 001gK000027bqDwQAI, 001gK000027Z1ZAQA0 | yes |
| duplicate contact: same email, upper case | Contact | THEO.WALSH@PRAAVIANETWORKS.EXAMPLE.COM | DUPLICATES_DETECTED | CRM_Reconcile_Contact_Duplicates | 003gK00001N2UHEQA3, 003gK00001N4PYLQA3 | yes |
| different company: similar name + ' Advisors', own website | Account | Quilova Security Advisors | DUPLICATES_DETECTED | CRM_Reconcile_Account_Duplicates | 001gK000027Yw32QAC, 001gK000027Z1aPQAS | observed |
| new contact without an account | Contact | proof.orphan@validation-proof.example.com | FIELD_CUSTOM_VALIDATION_EXCEPTION |  |  | yes |
