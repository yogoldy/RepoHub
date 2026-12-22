import Foundation
import Security

/// Keeps Google sign-ins in the Keychain and nowhere else, one item for each account.
struct DriveVault {
    enum Failure: Error { case unavailable }

    let service: String
    /// Only checks use their own Keychain file; the app uses the person's login Keychain.
    var isolatedKeychain: SecKeychain?

    private func item(_ account: String) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    private func search(_ account: String) -> [String: Any] {
        var query = item(account)
        if let keychain = isolatedKeychain { query[kSecMatchSearchList as String] = [keychain] }
        return query
    }

    func save(_ token: String, account: String) throws {
        let value = Data(token.utf8)
        var status = SecItemUpdate(search(account) as CFDictionary, [kSecValueData as String: value] as CFDictionary)
        if status == errSecItemNotFound {
            var new = item(account)
            new[kSecValueData as String] = value
            new[kSecAttrLabel as String] = "Repo Hub Google Drive"
            new[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
            if let keychain = isolatedKeychain { new[kSecUseKeychain as String] = keychain }
            status = SecItemAdd(new as CFDictionary, nil)
        }
        guard status == errSecSuccess else { throw Failure.unavailable }
    }

    /// nil means there is no sign-in. A locked Keychain is a failure, which is something else.
    func token(account: String) throws -> String? {
        var query = search(account)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var found: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &found)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let value = found as? Data, let token = String(data: value, encoding: .utf8) else {
            throw Failure.unavailable
        }
        return token
    }

    /// Every account with a saved sign-in, also when the app no longer has a record of it.
    func accounts() throws -> [String] {
        var query: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                    kSecReturnAttributes as String: true, kSecMatchLimit as String: kSecMatchLimitAll]
        if let keychain = isolatedKeychain { query[kSecMatchSearchList as String] = [keychain] }
        var found: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &found)
        if status == errSecItemNotFound { return [] }
        guard status == errSecSuccess, let items = found as? [[String: Any]] else { throw Failure.unavailable }
        return items.compactMap { $0[kSecAttrAccount as String] as? String }
    }

    func remove(account: String) throws {
        let status = SecItemDelete(search(account) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw Failure.unavailable }
    }
}
