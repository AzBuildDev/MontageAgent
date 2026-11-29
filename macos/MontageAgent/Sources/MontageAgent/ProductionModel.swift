import Foundation
import Security
import SwiftUI

struct ProductionModelBinding: Codable, Equatable, Sendable {
    static let builtIn = Self(id: "builtin-deepseek", baseURL: "https://api.deepseek.com/anthropic",
                              model: "deepseek-flash")
    let id: String
    let baseURL: String
    let model: String

    enum CodingKeys: String, CodingKey {
        case id, model
        case baseURL = "base_url"
    }

    var host: String { URL(string: baseURL)?.host ?? baseURL }

    func environment(workspaceRoot: String) throws -> [String: String] {
        guard let profile = ProductionModelRegistry.profiles.first(where: { $0.binding == self }) else {
            throw ProductionModelError.unavailable
        }
        let key = try ProductionModelRegistry.key(for: profile, workspaceRoot: workspaceRoot)
        let encoded = try JSONEncoder().encode(self)
        return [
            "MONTAGE_PRODUCTION_MODEL": String(decoding: encoded, as: UTF8.self),
            "MONTAGE_PRODUCTION_MODEL_KEY": key,
        ]
    }
}

struct ProductionModelProfile: Codable, Equatable, Identifiable {
    let name: String
    let binding: ProductionModelBinding
    private let pictureReview: Bool?
    private let reuseDeepSeekCredential: Bool?
    var id: String { binding.id }
    var supportsPictureReview: Bool {
        (pictureReview ?? true) && !(binding.baseURL == ProductionModelBinding.builtIn.baseURL && binding.model == "deepseek-v4-pro")
    }
    var usesExistingDeepSeekKey: Bool { reuseDeepSeekCredential == true }

    init(name: String, baseURL: String, model: String, supportsPictureReview: Bool = true,
         usesExistingDeepSeekKey: Bool = false) throws {
        let name = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let base = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: "/+$", with: "", options: .regularExpression)
        let model = model.trimmingCharacters(in: .whitespacesAndNewlines)
        let addressPattern = #"^https://[A-Za-z0-9.:-]+(?:/[A-Za-z0-9._~/-]+)?$"#
        guard !name.isEmpty, name.count <= 80,
              base.range(of: addressPattern, options: .regularExpression) != nil,
              let url = URLComponents(string: base), url.scheme == "https",
              let host = url.host, !host.isEmpty,
              !url.path.split(separator: "/").contains(where: { $0 == "." || $0 == ".." }),
              !url.path.hasSuffix("/v1"),
              model.range(of: #"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"#, options: .regularExpression) != nil
        else { throw ProductionModelError.invalid }
        guard !usesExistingDeepSeekKey || base == ProductionModelBinding.builtIn.baseURL else {
            throw ProductionModelError.invalid
        }
        self.name = name
        binding = ProductionModelBinding(id: UUID().uuidString.lowercased(), baseURL: base, model: model)
        pictureReview = supportsPictureReview
        reuseDeepSeekCredential = usesExistingDeepSeekKey
    }
}

enum ProductionModelError: LocalizedError {
    case invalid, unavailable, credential, builtInCredential, unsupported, unsupportedTextProbe
    case refusedCredential(Int), refusedImageProbe(Int), requestFailed(Int?), connection

    var errorDescription: String? {
        switch self {
        case .invalid: return "请填写名称、模型 ID 和 HTTPS 基础地址。地址省略 /v1/messages。"
        case .unavailable: return "此任务绑定的剪辑模型不可用。请检查 API 设置。"
        case .credential: return "无法从 macOS 钥匙串保存或读取此 API 密钥。"
        case .builtInCredential: return "缺少内置 DeepSeek Flash 的 API 凭据。请检查现有配置，或选择已添加的剪辑模型。"
        case .unsupported: return "API 测试失败。请检查地址、密钥、模型 ID，以及图片和工具调用支持。"
        case .unsupportedTextProbe: return "选片模型测试失败。请检查模型 ID 及工具调用支持。"
        case .refusedCredential(let status): return "所选 API 拒绝了凭据（HTTP \(status)）。请检查 API 密钥和模型访问权限。"
        case .refusedImageProbe(let status): return "所选 API 拒绝了图片测试（HTTP \(status)）。请确认模型支持图片输入和工具调用。"
        case .requestFailed(let status):
            return status.map { "所选 API 请求失败（HTTP \($0)）。" } ?? "API 没有返回有效的 HTTP 响应。"
        case .connection: return "无法连接所选 API。请检查服务地址和网络连接。"
        }
    }
}

enum ProductionModelRegistry {
    private static let defaultsKey = "montage.productionModelProfiles.v1"
    private static let service = "local.montage.production-model"

    static var profiles: [ProductionModelProfile] {
        guard let data = UserDefaults.standard.data(forKey: defaultsKey),
              let saved = try? JSONDecoder().decode([ProductionModelProfile].self, from: data) else { return [] }
        return saved
    }

    static func builtInPlannerAuth(environment: [String: String], workspaceRoot: String) throws -> [String: String] {
        let dedicated = ProcessInfo.processInfo.environment["DEEPSEEK_API_KEY"]
        if let dedicated, !dedicated.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return ["ANTHROPIC_AUTH_TOKEN": dedicated]
        }
        let endpoint = ProductionModelBinding.builtIn.baseURL
        if environment["ANTHROPIC_BASE_URL"] == endpoint {
            for name in ["ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"] {
                if let token = environment[name], !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    return [name: token]
                }
            }
        }
        let settings = URL(fileURLWithPath: workspaceRoot).appendingPathComponent(".claude/settings.local.json")
        if let data = try? Data(contentsOf: settings),
           let modelSettings = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
           let saved = modelSettings["env"] as? [String: String], saved["ANTHROPIC_BASE_URL"] == endpoint {
            for name in ["ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"] {
                if let token = saved[name], !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    return [name: token]
                }
            }
        }
        throw ProductionModelError.builtInCredential
    }

    @MainActor
    static func save(_ profile: ProductionModelProfile, key: String) throws {
        let all = profiles + [profile]
        let data = try JSONEncoder().encode(all)
        if !profile.usesExistingDeepSeekKey {
            var item = query(profile.binding)
            item[kSecValueData as String] = Data(key.utf8)
            guard SecItemAdd(item as CFDictionary, nil) == errSecSuccess else { throw ProductionModelError.credential }
        }
        UserDefaults.standard.set(data, forKey: defaultsKey)
    }

    static func existingDeepSeekKey(workspaceRoot: String) throws -> String {
        let base = ProcessInfo.processInfo.environment
        if let key = try? builtInPlannerAuth(environment: base, workspaceRoot: workspaceRoot).values.first {
            return key
        }
        let environment = ClaudeChildEnvironment.resolve(base: base, launchctlLookup: nil,
            shellSnapshot: { ClaudeChildEnvironment.cachedShellSnapshot(environment: $0) })
        let auth = try builtInPlannerAuth(environment: environment, workspaceRoot: workspaceRoot)
        guard let key = auth.values.first else { throw ProductionModelError.builtInCredential }
        return key
    }

    static func key(for profile: ProductionModelProfile, workspaceRoot: String) throws -> String {
        if profile.usesExistingDeepSeekKey {
            guard profile.binding.baseURL == ProductionModelBinding.builtIn.baseURL else { throw ProductionModelError.invalid }
            return try existingDeepSeekKey(workspaceRoot: workspaceRoot)
        }
        var item = query(profile.binding)
        item[kSecReturnData as String] = true
        item[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        guard SecItemCopyMatching(item as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data, let key = String(data: data, encoding: .utf8), !key.isEmpty
        else { throw ProductionModelError.credential }
        return key
    }

    private static func query(_ binding: ProductionModelBinding) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
         kSecAttrAccount as String: "\(binding.id)\n\(binding.baseURL)\n\(binding.model)"]
    }
}

private final class ProductionModelNoRedirect: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

enum ProductionModelProbe {
    static func checkStatus(_ status: Int?, picture: Bool = true) throws {
        guard let status else { throw ProductionModelError.requestFailed(nil) }
        switch status {
        case 200: return
        case 401, 403: throw ProductionModelError.refusedCredential(status)
        case 400, 415, 422:
            throw picture ? ProductionModelError.refusedImageProbe(status) : .requestFailed(status)
        default: throw ProductionModelError.requestFailed(status)
        }
    }

    static func request(_ profile: ProductionModelProfile, key: String) throws -> URLRequest {
        guard !key.isEmpty, key.utf8.allSatisfy({ (33...126).contains($0) }),
              let url = URL(string: profile.binding.baseURL + "/v1/messages") else { throw ProductionModelError.invalid }

        // A generated 16-by-16 red square. No source media is used for setup.
        let image = "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAF0lEQVR4nGP4z8BAEiJN9aiGUQ1DSgMAkPn/Afnh+ngAAAAASUVORK5CYII="
        let schema: [String: Any] = ["type": "object", "required": ["color"],
            "properties": ["color": ["type": "string", "enum": ["red", "blue", "green", "yellow"]]]]
        var content: [[String: Any]] = [["type": "text", "text": profile.supportsPictureReview
            ? "Identify the dominant color of the attached image. Submit it using the report_color tool."
            : "Submit the color red using the report_color tool."]]
        if profile.supportsPictureReview {
            content.append(["type": "image", "source": ["type": "base64", "media_type": "image/png", "data": image]])
        }
        var request = URLRequest(url: url, timeoutInterval: 45)
        request.httpMethod = "POST"
        request.setValue(key, forHTTPHeaderField: "x-api-key")
        request.setValue("2023-06-01", forHTTPHeaderField: "anthropic-version")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        var payload: [String: Any] = [
            "model": profile.binding.model, "max_tokens": 256,
            "messages": [["role": "user", "content": content]],
            "tools": [["name": "report_color", "description": "Report the dominant image color.", "input_schema": schema]],
            "tool_choice": ["type": "tool", "name": "report_color"],
        ]
        if profile.binding.baseURL == ProductionModelBinding.builtIn.baseURL {
            payload["thinking"] = ["type": "disabled"]
        }
        request.httpBody = try JSONSerialization.data(withJSONObject: payload)
        return request
    }

    static func check(_ profile: ProductionModelProfile, key: String) async throws {
        let request = try request(profile, key: key)
        let session = URLSession(configuration: .ephemeral, delegate: ProductionModelNoRedirect(), delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }
        do {
            let (bytes, response) = try await session.bytes(for: request)
            try checkStatus((response as? HTTPURLResponse)?.statusCode, picture: profile.supportsPictureReview)
            var data = Data()
            for try await byte in bytes {
                guard data.count < 1024 * 1024 else { throw ProductionModelError.unsupported }
                data.append(byte)
            }
            guard let body = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  body["model"] as? String == profile.binding.model, body["stop_reason"] as? String == "tool_use",
                  let blocks = body["content"] as? [[String: Any]],
                  blocks.filter({ $0["type"] as? String == "tool_use" }).count == 1,
                  blocks.contains(where: { $0["type"] as? String == "tool_use" && $0["name"] as? String == "report_color"
                      && ($0["input"] as? [String: String]) == ["color": "red"] })
            else { throw profile.supportsPictureReview ? ProductionModelError.unsupported : .unsupportedTextProbe }
        } catch let error as ProductionModelError {
            throw error
        } catch is URLError {
            throw ProductionModelError.connection
        } catch {
            throw profile.supportsPictureReview ? ProductionModelError.unsupported : .unsupportedTextProbe
        }
    }
}

struct ProductionModelSettings: View {
    @EnvironmentObject private var app: AppModel
    @State private var presented = false

    var body: some View {
        Section("剪辑模型") {
            LabeledContent("内置", value: "DeepSeek Flash")
            ForEach(app.productionModels) { profile in
                LabeledContent(profile.name, value: "\(profile.binding.model) · \(profile.supportsPictureReview ? "选片与图检" : "选片")")
            }
            Button("添加模型 API…") { presented = true }
        }
        .sheet(isPresented: $presented) { AddProductionModelSheet().environmentObject(app) }
    }
}

private struct AddProductionModelSheet: View {
    @EnvironmentObject private var app: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var address = ""
    @State private var identifier = ""
    @State private var key = ""
    @State private var useExistingKey = false
    @State private var reviewPictures = true
    @State private var allowsFrames = false
    @State private var testing = false
    @State private var error: String?

    private var isDeepSeek: Bool {
        address.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: "/+$", with: "", options: .regularExpression) == ProductionModelBinding.builtIn.baseURL
    }
    private var isDeepSeekPro: Bool {
        isDeepSeek && identifier.trimmingCharacters(in: .whitespacesAndNewlines) == "deepseek-v4-pro"
    }
    private var reuseKey: Bool { isDeepSeek && useExistingKey }
    private var pictureReview: Bool { reviewPictures && !isDeepSeekPro }

    var body: some View {
        Form {
            MontagePageTitle("添加模型 API")
            TextField("显示名称", text: $name)
            TextField("API 地址（HTTPS）", text: $address)
                .help("使用 Anthropic Messages 兼容地址。")
            TextField("模型 ID", text: $identifier)
            if isDeepSeek {
                Toggle("使用现有 DeepSeek 密钥", isOn: $useExistingKey)
            }
            if !reuseKey {
                SecureField("API 密钥", text: $key)
            }
            if isDeepSeekPro {
                LabeledContent("用途", value: "选片")
            } else {
                Toggle("用于检查画面", isOn: $reviewPictures)
            }
            if pictureReview {
                Toggle("允许向这个 API 发送图检静帧", isOn: $allowsFrames)
                Text("添加时只发送合成测试图。").font(.callout).foregroundStyle(.secondary)
            }
            if let error { Text(error).foregroundStyle(.red) }
            HStack {
                Button("取消") { dismiss() }.disabled(testing)
                Spacer()
                Button(testing ? "正在测试…" : "测试并添加") { add() }
                    .buttonStyle(.borderedProminent)
                    .disabled(testing || (pictureReview && !allowsFrames) || (!reuseKey && key.isEmpty))
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(24)
        .frame(width: 475)
        .interactiveDismissDisabled(testing)
    }

    private func add() {
        guard !pictureReview || allowsFrames else { return }
        error = nil
        do {
            let profile = try ProductionModelProfile(name: name, baseURL: address, model: identifier,
                                                     supportsPictureReview: pictureReview, usesExistingDeepSeekKey: reuseKey)
            let workspaceRoot = app.configuration.workspaceRoot
            let suppliedKey = key
            testing = true
            Task {
                defer { testing = false }
                do {
                    let credential = try await Task.detached {
                        try profile.usesExistingDeepSeekKey
                            ? ProductionModelRegistry.existingDeepSeekKey(workspaceRoot: workspaceRoot) : suppliedKey
                    }.value
                    try await ProductionModelProbe.check(profile, key: credential)
                    try app.addProductionModel(profile, key: credential)
                    key = ""
                    dismiss()
                } catch {
                    self.error = error.localizedDescription
                }
            }
        } catch {
            self.error = error.localizedDescription
        }
    }
}
