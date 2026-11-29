// gui-merge: no first-run account setup, start page, privacy, donation or update UI.
// These steal focus from agent tasks. They are default prefs, so a profile can override them.
pref("mail.provider.suppress_dialog_on_startup", true);
pref("mail.shell.checkDefaultClient", false);
pref("mailnews.start_page.enabled", false);
pref("mail.rights.version", 1);
pref("app.donation.eoy.version.viewed", 999);
pref("datareporting.policy.dataSubmissionPolicyBypassNotification", true);
pref("datareporting.healthreport.uploadEnabled", false);
pref("toolkit.telemetry.reportingpolicy.firstRun", false);
pref("app.update.auto", false);
