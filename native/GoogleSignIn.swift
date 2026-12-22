import CryptoKit
import Foundation
import Security

/// Google's addresses. The app always uses `google`; only checks put a stand-in here.
struct GoogleEndpoints {
    let authorize: URL
    let token: URL
    let revoke: URL
    let api: URL

    static let google = GoogleEndpoints(
        authorize: URL(string: "https://accounts.google.com/o/oauth2/v2/auth")!,
        token: URL(string: "https://oauth2.googleapis.com/token")!,
        revoke: URL(string: "https://oauth2.googleapis.com/revoke")!,
        api: URL(string: "https://www.googleapis.com")!)
}

/// The app's registration with Google, supplied when the app is built. Without it there is no Drive feature.
struct GoogleClient {
    let id: String
    let secret: String

    static func from(_ information: [String: Any]?) -> GoogleClient? {
        guard let id = information?["RepoHubGoogleClientID"] as? String,
              id.range(of: "^[0-9a-z-]{10,200}\\.apps\\.googleusercontent\\.com$", options: .regularExpression) != nil,
              let secret = information?["RepoHubGoogleClientSecret"] as? String, !secret.isEmpty else { return nil }
        return GoogleClient(id: id, secret: secret)
    }
}

enum GoogleFailure: Error {
    case offline, signedOut, notAllowed, cancelled, unexpected
}

/// What a finished sign-in gives. `account` is Google's fixed id for the person's Drive, not the address.
struct GoogleGrant {
    let account: String
    let email: String
    let refreshToken: String
    let access: GoogleAccess
}

struct GoogleAccess {
    let token: String
    let expires: Date
}

/// Requests to Google's sign-in service. Nothing is cached, no cookie is kept and no redirect is followed.
struct GoogleAccounts {
    static let scope = "https://www.googleapis.com/auth/drive.file"
    let client: GoogleClient
    var endpoints = GoogleEndpoints.google

    private final class NoRedirect: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }

    private func send(_ request: URLRequest) async throws -> (status: Int, body: [String: Any]) {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 30
        configuration.httpCookieAcceptPolicy = .never
        configuration.urlCache = nil
        let session = URLSession(configuration: configuration)
        defer { session.finishTasksAndInvalidate() }
        do {
            let (data, response) = try await session.data(for: request, delegate: NoRedirect())
            guard let status = (response as? HTTPURLResponse)?.statusCode else { throw GoogleFailure.unexpected }
            return (status, (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:])
        } catch is URLError {
            throw GoogleFailure.offline
        }
    }

    private func post(_ url: URL, _ fields: [String: String]) async throws -> (status: Int, body: [String: Any]) {
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
        request.httpBody = Data(Self.form(fields).utf8)
        return try await send(request)
    }

    static func form(_ fields: [String: String]) -> String {
        let plain = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
        return fields.sorted { $0.key < $1.key }
            .map { $0.key + "=" + ($0.value.addingPercentEncoding(withAllowedCharacters: plain) ?? "") }
            .joined(separator: "&")
    }

    private func access(from body: [String: Any]) throws -> GoogleAccess {
        guard let token = body["access_token"] as? String, !token.isEmpty,
              let seconds = body["expires_in"] as? Double else { throw GoogleFailure.unexpected }
        return GoogleAccess(token: token, expires: Date().addingTimeInterval(seconds - 120))
    }

    /// Turn the one-time code into a sign-in, and ask Google whose it is.
    func grant(code: String, verifier: String, redirect: String) async throws -> GoogleGrant {
        let answer = try await post(endpoints.token, [
            "client_id": client.id, "client_secret": client.secret, "code": code, "code_verifier": verifier,
            "grant_type": "authorization_code", "redirect_uri": redirect])
        guard answer.status == 200 else { throw answer.status >= 500 ? GoogleFailure.offline : GoogleFailure.unexpected }
        let access = try access(from: answer.body)
        guard let refresh = answer.body["refresh_token"] as? String, !refresh.isEmpty else { throw GoogleFailure.unexpected }
        guard (answer.body["scope"] as? String)?.split(separator: " ").contains(Substring(Self.scope)) == true else {
            throw GoogleFailure.notAllowed  // Withdrawing it could also end an earlier, complete sign-in.
        }
        let user = try await user(of: access)
        return GoogleGrant(account: user.account, email: user.email, refreshToken: refresh, access: access)
    }

    private func user(of access: GoogleAccess) async throws -> (account: String, email: String) {
        var request = URLRequest(url: URL(string: endpoints.api.absoluteString
            + "/drive/v3/about?fields=user(permissionId,emailAddress)")!)
        request.setValue("Bearer " + access.token, forHTTPHeaderField: "Authorization")
        let about = try await send(request)
        guard about.status == 200, let user = about.body["user"] as? [String: Any],
              let account = user["permissionId"] as? String,
              account.range(of: "^[A-Za-z0-9_-]{1,64}$", options: .regularExpression) != nil,
              let email = user["emailAddress"] as? String, !email.isEmpty else { throw GoogleFailure.unexpected }
        return (account, email)
    }

    func refresh(_ token: String) async throws -> GoogleAccess {
        let answer = try await post(endpoints.token, ["client_id": client.id, "client_secret": client.secret,
                                                      "grant_type": "refresh_token", "refresh_token": token])
        if answer.status == 200 { return try access(from: answer.body) }
        // Only Google's own word that the sign-in is over counts as signed out.
        throw answer.body["error"] as? String == "invalid_grant" ? GoogleFailure.signedOut : GoogleFailure.offline
    }

    /// Withdraw a saved sign-in, but only if it really belongs to this account.
    func withdraw(_ token: String, account: String) async -> Bool {
        do {
            guard try await user(of: refresh(token)).account == account else { return false }
            return await revoke(token)
        } catch { return error as? GoogleFailure == .signedOut }
    }

    /// True only when Google confirmed it, or no longer knows the sign-in.
    func revoke(_ token: String) async -> Bool {
        guard let answer = try? await post(endpoints.revoke, ["token": token]) else { return false }
        return answer.status == 200 || (answer.status == 400 && answer.body["error"] as? String == "invalid_token")
    }
}

/// One sign-in in the person's own browser. The answer comes to an address on this Mac that exists only for it.
final class GoogleSignIn: @unchecked Sendable {
    private let accounts: GoogleAccounts
    private let openBrowser: (URL) -> Void
    private let lock = NSLock()
    private var stopped = false

    init(accounts: GoogleAccounts, openBrowser: @escaping (URL) -> Void) {
        self.accounts = accounts
        self.openBrowser = openBrowser
    }

    func cancel() {
        lock.lock()
        stopped = true
        lock.unlock()
    }

    private var isStopped: Bool {
        lock.lock()
        defer { lock.unlock() }
        return stopped
    }

    static func randomText() throws -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else { throw GoogleFailure.unexpected }
        return urlSafe(Data(bytes))
    }

    static func urlSafe(_ data: Data) -> String {
        data.base64EncodedString().replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "=", with: "")
    }

    func run(timeout: TimeInterval = 300) async throws -> GoogleGrant {
        let verifier = try Self.randomText()
        let state = try Self.randomText()
        let listener = try LoopbackListener()
        defer { listener.close() }
        let redirect = "http://127.0.0.1:\(listener.port)"
        let query = GoogleAccounts.form([
            "client_id": accounts.client.id, "redirect_uri": redirect, "response_type": "code",
            "scope": GoogleAccounts.scope, "state": state, "code_challenge_method": "S256",
            "code_challenge": Self.urlSafe(Data(SHA256.hash(data: Data(verifier.utf8)))),
            "access_type": "offline", "prompt": "select_account consent"])
        openBrowser(URL(string: accounts.endpoints.authorize.absoluteString + "?" + query)!)
        let deadline = Date().addingTimeInterval(timeout)
        let code: String = try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(with: Result { try self.waitForCode(listener, state: state, until: deadline) })
            }
        }
        return try await accounts.grant(code: code, verifier: verifier, redirect: redirect)
    }

    /// Ignores every request that doesn't carry this sign-in's own state, and keeps waiting.
    private func waitForCode(_ listener: LoopbackListener, state: String, until deadline: Date) throws -> String {
        while Date() < deadline, !isStopped {
            guard let request = listener.next(within: 0.2) else { continue }
            guard let answer = Self.answer(to: request.target, state: state) else {
                request.reply(status: "404 Not Found", text: "Nothing here.")
                continue
            }
            switch answer {
            case .success(let code):
                request.reply(status: "200 OK", text: "Repo Hub has received the sign-in. You can close this page.")
                return code
            case .failure(let failure):
                request.reply(status: "200 OK", text: "Google Drive was not linked. You can close this page.")
                throw failure
            }
        }
        throw GoogleFailure.cancelled
    }

    static func answer(to target: String, state: String) -> Result<String, GoogleFailure>? {
        guard let parts = URLComponents(string: target), parts.path == "/" || parts.path.isEmpty else { return nil }
        let items = parts.queryItems ?? []
        func only(_ name: String) -> String? {
            let found = items.filter { $0.name == name }
            return found.count == 1 ? found[0].value : nil
        }
        guard only("state") == state else { return nil }
        if let code = only("code"), !code.isEmpty { return .success(code) }
        return .failure(only("error") == "access_denied" ? .notAllowed : .unexpected)
    }
}

/// Accepts short requests from this Mac only, on a port that macOS picks.
final class LoopbackListener: @unchecked Sendable {
    struct Request {
        let target: String
        let connection: Int32

        func reply(status: String, text: String) {
            let page = "<!doctype html><meta charset=\"utf-8\"><title>Repo Hub</title><p>" + text + "</p>"
            let reply = "HTTP/1.1 \(status)\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: \(page.utf8.count)\r\n"
                + "Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nConnection: close\r\n\r\n" + page
            _ = reply.withCString { Darwin.send(connection, $0, strlen($0), 0) }
            Darwin.close(connection)
        }
    }

    private let descriptor: Int32
    let port: UInt16

    init() throws {
        let descriptor = socket(AF_INET, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw GoogleFailure.unexpected }
        self.descriptor = descriptor
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        let listening = withUnsafeMutablePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(descriptor, $0, length) == 0 && listen(descriptor, 8) == 0 && getsockname(descriptor, $0, &length) == 0
            }
        }
        port = UInt16(bigEndian: address.sin_port)
        guard listening, port != 0 else {
            Darwin.close(descriptor)
            throw GoogleFailure.unexpected
        }
    }

    func close() { Darwin.close(descriptor) }

    func next(within seconds: TimeInterval) -> Request? {
        guard Self.isReadable(descriptor, within: seconds) else { return nil }
        let connection = accept(descriptor, nil, nil)
        guard connection >= 0 else { return nil }
        var on: Int32 = 1
        setsockopt(connection, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
        var received = Data()
        let deadline = Date().addingTimeInterval(2)
        var buffer = [UInt8](repeating: 0, count: 4096)
        while received.count < 16_384, received.range(of: Data("\r\n\r\n".utf8)) == nil {
            guard Self.isReadable(connection, within: deadline.timeIntervalSinceNow) else { break }
            let count = recv(connection, &buffer, buffer.count, 0)
            guard count > 0 else { break }
            received.append(contentsOf: buffer[0..<count])
        }
        let words = String(decoding: received.prefix { $0 != 13 }, as: UTF8.self).split(separator: " ")
        guard received.range(of: Data("\r\n\r\n".utf8)) != nil, words.count == 3, words[0] == "GET" else {
            Darwin.close(connection)
            return nil
        }
        return Request(target: String(words[1]), connection: connection)
    }

    private static func isReadable(_ descriptor: Int32, within seconds: TimeInterval) -> Bool {
        var waiting = pollfd(fd: descriptor, events: Int16(POLLIN), revents: 0)
        return seconds > 0 && poll(&waiting, 1, Int32(seconds * 1000)) == 1
    }
}
