//! Persistent key storage using OS keyring for asset signing
//!
//! Security features:
//! - Keys stored in OS credential manager (Windows Credential Manager, macOS Keychain, Linux Secret Service)
//! - Ed25519 signatures over SHA-256 hashes
//! - Base64 encoding for safe storage
//! - Automatic key generation with OsRng

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey, SECRET_KEY_LENGTH};
use keyring::Entry;
use rand::rngs::OsRng;
use rand::RngCore;
use sha2::{Digest, Sha256};

/// Reject the in-memory mock. `keyring` selects it when no OS credential
/// store was compiled in, and that store does not persist anything.
fn require_os_credential_store(
    builder: &keyring::credential::CredentialBuilder,
) -> Result<(), String> {
    if builder
        .as_any()
        .is::<keyring::mock::MockCredentialBuilder>()
    {
        return Err(
            "OS credential store is unavailable: keyring is using its in-memory mock, which does not persist secrets"
                .to_string(),
        );
    }
    Ok(())
}

/// KeyStore manages persistent signing keys using the OS keyring
pub struct KeyStore {
    signing_key: SigningKey,
    verifying_key: VerifyingKey,
}

impl KeyStore {
    /// Load existing key from OS keyring or generate a new one
    ///
    /// Keys are stored with the service name "AstraWeave-AssetSigning"
    /// and the provided key_name as the account/username.
    ///
    /// # Arguments
    /// * `key_name` - Identifier for the key (e.g., "developer_signing_key")
    ///
    /// # Errors
    /// Returns error if keyring is unavailable or key operations fail
    pub fn load_or_generate(key_name: &str) -> Result<Self, String> {
        require_os_credential_store(keyring::default::default_credential_builder().as_ref())?;
        let service = "AstraWeave-AssetSigning";
        let entry = Entry::new(service, key_name)
            .map_err(|e| format!("Failed to access OS keyring: {}", e))?;
        Self::load_or_generate_with(&entry, key_name)
    }

    /// Load or generate using an already-opened entry.
    ///
    /// `load_or_generate` opens the OS keyring. Tests pass an in-memory entry
    /// so the same statements run without that store.
    fn load_or_generate_with(entry: &Entry, key_name: &str) -> Result<Self, String> {
        let signing_key = match entry.get_password() {
            Ok(encoded_key) => {
                // Decode existing key from base64
                let key_bytes = BASE64
                    .decode(encoded_key)
                    .map_err(|e| format!("Failed to decode stored key: {}", e))?;

                if key_bytes.len() != SECRET_KEY_LENGTH {
                    return Err(format!(
                        "Stored key has invalid length: {} (expected {})",
                        key_bytes.len(),
                        SECRET_KEY_LENGTH
                    ));
                }

                let mut key_array = [0u8; SECRET_KEY_LENGTH];
                key_array.copy_from_slice(&key_bytes);
                SigningKey::from_bytes(&key_array)
            }
            // A missing entry is the only case that generates a key.
            // PlatformFailure, NoStorageAccess, BadEncoding, and Ambiguous
            // must surface. Treating them as "no key" would overwrite a
            // stored key after a store outage.
            Err(keyring::Error::NoEntry) => {
                // Generate new key and store it. ed25519-dalek 3's
                // SigningKey::generate takes a rand_core 0.10 RNG. This crate
                // still draws the seed from rand 0.8's OsRng.
                let mut seed = [0u8; SECRET_KEY_LENGTH];
                OsRng.fill_bytes(&mut seed);
                let new_key = SigningKey::from_bytes(&seed);
                let encoded = BASE64.encode(new_key.to_bytes());

                entry
                    .set_password(&encoded)
                    .map_err(|e| format!("Failed to store key in OS keyring: {}", e))?;

                eprintln!("Generated new signing key: {}", key_name);
                new_key
            }
            Err(err) => {
                return Err(format!("Failed to read signing key from OS keyring: {err}"));
            }
        };

        let verifying_key = VerifyingKey::from(&signing_key);

        Ok(Self {
            signing_key,
            verifying_key,
        })
    }

    /// Export the public key to PEM format file
    ///
    /// # Arguments
    /// * `path` - Output file path for the PEM-encoded public key
    pub fn export_public_key(&self, path: &str) -> Result<(), String> {
        let public_key_bytes = self.verifying_key.as_bytes();
        let encoded = BASE64.encode(public_key_bytes);

        let pem_content = format!(
            "-----BEGIN PUBLIC KEY-----\n{}\n-----END PUBLIC KEY-----\n",
            encoded
        );

        std::fs::write(path, pem_content).map_err(|e| format!("Failed to write public key: {}", e))
    }

    /// Import a public key from PEM format file
    ///
    /// # Arguments
    /// * `path` - Path to PEM-encoded public key file
    pub fn import_public_key(path: &str) -> Result<VerifyingKey, String> {
        let pem_content = std::fs::read_to_string(path)
            .map_err(|e| format!("Failed to read public key: {}", e))?;

        // Strip PEM header/footer and whitespace
        let key_data: String = pem_content
            .lines()
            .filter(|line| !line.starts_with("-----"))
            .collect::<Vec<_>>()
            .join("");

        let key_bytes = BASE64
            .decode(key_data.trim())
            .map_err(|e| format!("Failed to decode public key: {}", e))?;

        if key_bytes.len() != 32 {
            return Err(format!(
                "Invalid public key length: {} (expected 32)",
                key_bytes.len()
            ));
        }

        let mut key_array = [0u8; 32];
        key_array.copy_from_slice(&key_bytes);

        VerifyingKey::from_bytes(&key_array)
            .map_err(|e| format!("Invalid Ed25519 public key: {}", e))
    }

    /// Sign JSON manifest data
    ///
    /// # Arguments
    /// * `manifest_json` - The JSON string to sign
    ///
    /// # Returns
    /// Base64-encoded signature
    pub fn sign(&self, manifest_json: &str) -> String {
        let mut hasher = Sha256::new();
        hasher.update(manifest_json.as_bytes());
        let hash = hasher.finalize();

        let signature: Signature = self.signing_key.sign(&hash);
        BASE64.encode(signature.to_bytes())
    }

    /// Verify a signature on JSON manifest data
    ///
    /// # Arguments
    /// * `public_key` - The verifying key to use
    /// * `manifest_json` - The JSON string that was signed
    /// * `signature_b64` - Base64-encoded signature
    ///
    /// # Returns
    /// `Ok(true)` if signature is valid, `Ok(false)` if invalid, `Err` on parse errors
    pub fn verify(
        public_key: &VerifyingKey,
        manifest_json: &str,
        signature_b64: &str,
    ) -> Result<bool, String> {
        let sig_bytes = BASE64
            .decode(signature_b64)
            .map_err(|e| format!("Failed to decode signature: {}", e))?;

        if sig_bytes.len() != 64 {
            return Err(format!(
                "Invalid signature length: {} (expected 64)",
                sig_bytes.len()
            ));
        }

        let mut sig_array = [0u8; 64];
        sig_array.copy_from_slice(&sig_bytes);
        let signature = Signature::from_bytes(&sig_array);

        let mut hasher = Sha256::new();
        hasher.update(manifest_json.as_bytes());
        let hash = hasher.finalize();

        Ok(public_key.verify_strict(&hash, &signature).is_ok())
    }

    /// Build a store from a seed. Tests use this so sign/verify does not
    /// need the OS keyring.
    #[cfg(test)]
    fn from_seed(seed: [u8; SECRET_KEY_LENGTH]) -> Self {
        let signing_key = SigningKey::from_bytes(&seed);
        let verifying_key = VerifyingKey::from(&signing_key);
        Self {
            signing_key,
            verifying_key,
        }
    }

    /// Get the verifying (public) key
    pub fn verifying_key(&self) -> &VerifyingKey {
        &self.verifying_key
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_keystore_sign_verify() {
        let keystore = KeyStore::from_seed([7u8; 32]);
        let message = r#"{"entries":[{"src":"test.png","out":"test.ktx2"}]}"#;

        let signature = keystore.sign(message);
        let verified = KeyStore::verify(keystore.verifying_key(), message, &signature).unwrap();

        assert!(verified, "Signature verification should succeed");
    }

    #[test]
    fn test_keystore_tamper_detection() {
        let keystore = KeyStore::from_seed([9u8; 32]);
        let message = r#"{"entries":[{"src":"test.png","out":"test.ktx2"}]}"#;
        let tampered = r#"{"entries":[{"src":"evil.png","out":"test.ktx2"}]}"#;

        let signature = keystore.sign(message);
        let verified = KeyStore::verify(keystore.verifying_key(), tampered, &signature).unwrap();

        assert!(!verified, "Tampered message should fail verification");

        let mut bad_sig = base64::engine::general_purpose::STANDARD
            .decode(signature)
            .unwrap();
        bad_sig[0] ^= 0xff;
        let bad_b64 = base64::engine::general_purpose::STANDARD.encode(bad_sig);
        let verified_sig = KeyStore::verify(keystore.verifying_key(), message, &bad_b64).unwrap();
        assert!(!verified_sig, "Tampered signature should fail verification");
    }

    #[test]
    fn test_export_import_public_key() {
        let keystore = KeyStore::from_seed([11u8; 32]);
        let temp_path = "test_pubkey.pem";

        keystore.export_public_key(temp_path).unwrap();
        let imported_key = KeyStore::import_public_key(temp_path).unwrap();

        assert_eq!(
            keystore.verifying_key().as_bytes(),
            imported_key.as_bytes(),
            "Exported and imported keys should match"
        );

        std::fs::remove_file(temp_path).ok();
    }

    fn memory_entry() -> Entry {
        Entry::new_with_credential(Box::new(keyring::mock::MockCredential::default()))
    }

    #[test]
    fn load_or_generate_length_check_and_generate_without_os_keyring() {
        let wrong_bytes = [1u8; 31];
        let wrong = memory_entry();
        wrong.set_password(&BASE64.encode(wrong_bytes)).unwrap();
        let err = match KeyStore::load_or_generate_with(&wrong, "wrong-length") {
            Err(err) => err,
            Ok(_) => panic!("wrong-length stored key must error"),
        };
        assert_eq!(
            err,
            format!(
                "Stored key has invalid length: {} (expected {})",
                wrong_bytes.len(),
                SECRET_KEY_LENGTH
            )
        );

        let long_bytes = [1u8; 33];
        let long = memory_entry();
        long.set_password(&BASE64.encode(long_bytes)).unwrap();
        let err = match KeyStore::load_or_generate_with(&long, "long-secret") {
            Err(err) => err,
            Ok(_) => panic!("wrong-length stored key must error"),
        };
        assert_eq!(
            err,
            format!(
                "Stored key has invalid length: {} (expected {})",
                long_bytes.len(),
                SECRET_KEY_LENGTH
            )
        );

        let seed = [42u8; SECRET_KEY_LENGTH];
        let good = memory_entry();
        good.set_password(&BASE64.encode(seed)).unwrap();
        let loaded = KeyStore::load_or_generate_with(&good, "good-key").unwrap();
        let expected = SigningKey::from_bytes(&seed);
        assert_eq!(
            loaded.verifying_key().as_bytes(),
            expected.verifying_key().as_bytes()
        );

        let fresh = memory_entry();
        let generated = KeyStore::load_or_generate_with(&fresh, "generated-key").unwrap();
        let stored = fresh.get_password().unwrap();
        let stored_bytes = BASE64.decode(stored).unwrap();
        assert_eq!(stored_bytes.len(), SECRET_KEY_LENGTH);
        let mut stored_seed = [0u8; SECRET_KEY_LENGTH];
        stored_seed.copy_from_slice(&stored_bytes);
        assert_ne!(stored_seed, [0u8; SECRET_KEY_LENGTH]);
        let from_stored = SigningKey::from_bytes(&stored_seed);
        assert_eq!(
            generated.verifying_key().as_bytes(),
            from_stored.verifying_key().as_bytes()
        );

        let loaded_again = KeyStore::load_or_generate_with(&fresh, "generated-key").unwrap();
        assert_eq!(
            loaded_again.verifying_key().as_bytes(),
            generated.verifying_key().as_bytes()
        );

        let fresh_other = memory_entry();
        let generated_other =
            KeyStore::load_or_generate_with(&fresh_other, "generated-key-other").unwrap();
        let stored_other = fresh_other.get_password().unwrap();
        let stored_bytes_other = BASE64.decode(stored_other).unwrap();
        assert_eq!(stored_bytes_other.len(), SECRET_KEY_LENGTH);
        let mut stored_seed_other = [0u8; SECRET_KEY_LENGTH];
        stored_seed_other.copy_from_slice(&stored_bytes_other);
        assert_ne!(stored_seed, stored_seed_other);
        let from_stored_other = SigningKey::from_bytes(&stored_seed_other);
        assert_eq!(
            generated_other.verifying_key().as_bytes(),
            from_stored_other.verifying_key().as_bytes()
        );
    }

    #[test]
    #[ignore = "Requires OS keyring access and may be flaky in CI"]
    fn test_key_persistence() {
        let key_name = "test_key_persistence";

        // First load - generates key
        let keystore1 = KeyStore::load_or_generate(key_name).unwrap();
        let pubkey1 = keystore1.verifying_key().as_bytes();

        // Second load - should retrieve same key
        let keystore2 = KeyStore::load_or_generate(key_name).unwrap();
        let pubkey2 = keystore2.verifying_key().as_bytes();

        assert_eq!(pubkey1, pubkey2, "Keys should persist across loads");
    }

    #[test]
    fn mock_credential_store_is_a_hard_error() {
        let builder = keyring::mock::default_credential_builder();
        let err = require_os_credential_store(builder.as_ref())
            .expect_err("the in-memory mock must be rejected");
        assert!(err.contains("in-memory mock"), "unexpected error: {err}");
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

    #[test]
    fn read_errors_other_than_missing_entry_do_not_generate_a_key() {
        let cases = [
            keyring::Error::NoStorageAccess(Box::new(std::io::Error::new(
                std::io::ErrorKind::Other,
                "credential store unavailable",
            ))),
            keyring::Error::PlatformFailure(Box::new(std::io::Error::new(
                std::io::ErrorKind::Other,
                "platform failure",
            ))),
            keyring::Error::BadEncoding(vec![0xff, 0xfe]),
            keyring::Error::TooLong("password".to_string(), 4),
            keyring::Error::Invalid("service".to_string(), "rejected".to_string()),
        ];
        for err_in in cases {
            let entry = memory_entry();
            let mock: &keyring::mock::MockCredential = entry
                .get_credential()
                .downcast_ref()
                .expect("memory entry is a mock credential");
            let label = err_in.to_string();
            mock.set_error(err_in);
            let err = match KeyStore::load_or_generate_with(&entry, "unavailable-store") {
                Err(err) => err,
                Ok(_) => panic!("read failure {label} must not generate a new key"),
            };
            assert!(
                err.starts_with("Failed to read signing key from OS keyring:"),
                "read failure {label} was swallowed: {err}"
            );
            let stored = entry
                .get_password()
                .expect_err("generated key must not be stored");
            assert!(
                matches!(stored, keyring::Error::NoEntry),
                "store was written after {label}: {stored}"
            );
        }
    }

    /// Writes through one entry and reads through a new entry with the same
    /// service and user. The mock store keeps the secret on the entry only,
    /// so this fails when no OS store is compiled in.
    #[test]
    #[ignore = "needs an unlocked OS credential store"]
    fn separate_entries_share_one_persisted_secret() {
        let service = "AstraWeave-AssetSigning-regression";
        let user = format!("aw-807-{}", std::process::id());
        let secret = "persisted-signing-material";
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
