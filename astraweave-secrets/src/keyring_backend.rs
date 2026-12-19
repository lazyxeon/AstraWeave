use super::backend::{SecretBackend, SecretValue};
use keyring::Entry;

const SERVICE_NAME: &str = "astraweave.secrets";

#[derive(Default)]
pub struct KeyringBackend;

impl KeyringBackend {
    pub fn new() -> Self {
        Self
    }
}

/// Reject the in-memory mock. `keyring` selects it when no OS credential
/// store was compiled in, and that store does not persist anything.
fn require_os_credential_store(
    builder: &keyring::credential::CredentialBuilder,
) -> anyhow::Result<()> {
    if builder
        .as_any()
        .is::<keyring::mock::MockCredentialBuilder>()
    {
        anyhow::bail!(
            "OS credential store is unavailable: keyring is using its in-memory mock, which does not persist secrets"
        );
    }
    Ok(())
}

fn open_entry(key: &str) -> anyhow::Result<Entry> {
    require_os_credential_store(keyring::default::default_credential_builder().as_ref())?;
    Entry::new(SERVICE_NAME, key).map_err(Into::into)
}

impl SecretBackend for KeyringBackend {
    fn get(&self, key: &str) -> anyhow::Result<SecretValue> {
        let entry = open_entry(key)?;
        let password = entry.get_password()?;
        Ok(SecretValue::from_str(&password))
    }

    fn set(&self, key: &str, value: SecretValue) -> anyhow::Result<()> {
        let entry = open_entry(key)?;
        entry.set_password(value.as_str()?)?;
        Ok(())
    }

    fn delete(&self, key: &str) -> anyhow::Result<()> {
        let entry = open_entry(key)?;
        entry.delete_credential()?;
        Ok(())
    }

    fn list_keys(&self) -> anyhow::Result<Vec<String>> {
        // Note: keyring doesn't support listing, return empty for now
        // Real implementation would track keys in separate metadata
        Ok(Vec::new())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mock_credential_store_is_a_hard_error() {
        let builder = keyring::mock::default_credential_builder();
        let err = require_os_credential_store(builder.as_ref())
            .expect_err("the in-memory mock must be rejected");
        let message = err.to_string();
        assert!(
            message.contains("in-memory mock"),
            "unexpected error: {message}"
        );
    }

    #[test]
    fn default_credential_builder_is_not_the_mock_store() {
        let builder = keyring::default::default_credential_builder();
        assert!(
            !builder
                .as_any()
                .is::<keyring::mock::MockCredentialBuilder>(),
            "keyring default store is the in-memory mock, so secrets do not persist"
        );
        assert!(
            matches!(
                builder.persistence(),
                keyring::credential::CredentialPersistence::UntilDelete
            ),
            "OS credential store must keep secrets until they are deleted"
        );
    }

    /// Writes through one entry and reads through a new entry with the same
    /// service and user. The mock store keeps the secret on the entry only,
    /// so this fails when no OS store is compiled in.
    #[test]
    #[ignore = "needs an unlocked OS credential store"]
    fn separate_entries_share_one_persisted_secret() {
        let service = SERVICE_NAME;
        let user = format!("aw-807-{}", std::process::id());
        let secret = "persisted-secret";
        let writer = Entry::new(service, &user).expect("open writer");
        writer
            .set_password(secret)
            .expect("OS credential store rejected the write");
        let reader = Entry::new(service, &user).expect("open reader");
        let got = reader
            .get_password()
            .expect("a new entry must read the secret the first entry stored");
        assert_eq!(got, secret);
        writer.delete_credential().expect("cleanup");
    }
}
