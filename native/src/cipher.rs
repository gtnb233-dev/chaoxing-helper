use aes::cipher::{block_padding::Pkcs7, BlockEncryptMut, KeyIvInit};
use base64::{engine::general_purpose::STANDARD as BASE64, Engine as _};
use md5::{Digest, Md5};

use crate::config::AES_KEY;

type Aes128CbcEnc = cbc::Encryptor<aes::Aes128>;

/// AES-128-CBC + PKCS7 encryption identical to `api/cipher.py::AESCipher.encrypt`.
pub fn aes_encrypt_b64(plaintext: &str) -> String {
    let key = AES_KEY.as_bytes();
    let iv = AES_KEY.as_bytes();
    let bytes = plaintext.as_bytes();
    // PKCS7 always appends 1..=16 padding bytes, so buffer size is len + 16.
    let mut buf = vec![0u8; bytes.len() + 16];
    buf[..bytes.len()].copy_from_slice(bytes);
    let ct = Aes128CbcEnc::new_from_slices(key, iv)
        .expect("AES_KEY must be 16 bytes")
        .encrypt_padded_mut::<Pkcs7>(&mut buf, bytes.len())
        .expect("buffer sized for PKCS7");
    BASE64.encode(ct)
}

/// Video progress log `enc` MD5 signature identical to `api/base.py::Chaoxing.get_enc`.
pub fn video_enc(
    clazz_id: &str,
    job_id: &str,
    object_id: &str,
    playing_time: i64,
    duration: i64,
    user_id: &str,
) -> String {
    let raw = format!(
        "[{}][{}][{}][{}][{}][d_yHJ!$pdA~5][{}][0_{}]",
        clazz_id,
        user_id,
        job_id,
        object_id,
        playing_time * 1000,
        duration * 1000,
        duration
    );
    let mut hasher = Md5::new();
    hasher.update(raw.as_bytes());
    hex::encode(hasher.finalize())
}
