import SwiftUI
import UniformTypeIdentifiers

struct GuidedFootageMatch: Decodable {
    let mediaRoot: String
    let localBinding: MontageLocalSourceBinding?
    let windowsDatabase: String?
    let windowsSHA256: String?

    enum CodingKeys: String, CodingKey {
        case mediaRoot = "media_root", localBinding = "local_binding"
        case windowsDatabase = "windows_database", windowsSHA256 = "windows_sha256"
    }

    func source(workspace: String) -> MontageMaterialSource? {
        if let localBinding, windowsDatabase == nil, windowsSHA256 == nil,
           localBinding.mediaRoot == mediaRoot, localBinding.isValid(workspaceRoot: workspace) {
            return .localVerifiedFTS(localBinding)
        }
        if localBinding == nil, let windowsDatabase, let windowsSHA256,
           MontageContextSnapshot.isAbsoluteFilePath(windowsDatabase),
           MontageContextSnapshot.isValidSHA256(windowsSHA256) {
            return .database(path: windowsDatabase, expectedSHA256: windowsSHA256)
        }
        return nil
    }
}

struct MontageMaterialScopePicker: View {
    private enum SourceFile {
        case directory, database, inventory

        var contentTypes: [UTType] {
            switch self {
            case .directory: return [.folder]
            case .database: return MontageContextEditorView.databaseSourceContentTypes
            case .inventory: return [.json]
            }
        }
    }

    @EnvironmentObject private var model: AppModel
    @ObservedObject var store: MontageOrchestrationStore
    var allowsDirectory: Bool
    var isDisabled = false
    var showsConfiguredFolderShortcut = false
    @State private var pickerKind = SourceFile.directory
    @State private var pickerPresented = false
    @State private var configurationAtOpen: AppConfiguration?
    @State private var bindingFolder = false
    @State private var error: String?
    @State private var selectedFolder: String?
    @State private var importWindowsPresented = false
    @State private var importedWindows = false

    var body: some View {
        let source = store.state.materialSource
        let match = source.flatMap { selected in
            model.guidedFootageMatch.flatMap { $0.source(workspace: store.state.workspaceRoot) == selected ? $0 : nil }
        }
        let path = match?.mediaRoot ?? source?.localBinding?.mediaRoot ?? source?.path
        let incompatible = source?.localBinding != nil && !allowsDirectory
        let showsConfiguredDirectory = allowsDirectory && showsConfiguredFolderShortcut && source == nil
        let sourceTitle = source?.localBinding != nil ? "本地索引已匹配" : (match?.windowsDatabase != nil ? "Windows 索引已匹配" : nil)
        VStack(alignment: .leading, spacing: 10) {
            if showsConfiguredFolderShortcut {
                if bindingFolder {
                    ProgressView("正在匹配素材索引").controlSize(.small)
                        .frame(maxWidth: .infinity, minHeight: 139, alignment: .center)
                        .background(MontageAppearance.canvas, in: RoundedRectangle(cornerRadius: 14))
                } else if let path, let source {
                    VStack(alignment: .leading, spacing: 9) {
                        Image(systemName: source.localBinding != nil || match != nil ? "folder.fill" : "film.stack")
                            .font(.system(size: 26, weight: .medium)).foregroundStyle(Color.accentColor)
                            .accessibilityHidden(true)
                        Text(URL(fileURLWithPath: path).lastPathComponent)
                            .font(.system(size: 17, weight: .semibold)).lineLimit(2).truncationMode(.middle)
                            .help(path)
                            .accessibilityIdentifier("production-material-scope")
                        Label(sourceTitle ?? (source.kind == "database" ? "Windows 索引" : "已选素材清单"),
                              systemImage: "checkmark.circle")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                    .padding(14)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(MontageAppearance.canvas, in: RoundedRectangle(cornerRadius: 14))
                } else if allowsDirectory {
                    folderButton
                }
            }
            HStack(spacing: 9) {
                if !showsConfiguredFolderShortcut {
                    Label("选片范围", systemImage: "folder").fontWeight(.medium)
                    Text(path ?? "未选择").lineLimit(1).truncationMode(.middle)
                        .foregroundStyle(.secondary).help(path ?? "")
                        .accessibilityIdentifier("production-material-scope")
                }
                if allowsDirectory && showsConfiguredFolderShortcut && source != nil {
                    Button("更换文件夹") { pick(.directory) }
                        .accessibilityIdentifier("production-choose-media-root")
                }
                if allowsDirectory, !showsConfiguredFolderShortcut {
                    Button(source?.localBinding == nil ? "选择素材目录…" : "更换素材目录…") { pick(.directory) }
                        .accessibilityIdentifier("production-choose-media-root")
                }
                if showsConfiguredDirectory {
                    Button("用常用目录") { bindFolder(nil) }.buttonStyle(.link)
                        .accessibilityIdentifier("production-use-configured-root")
                }
                Spacer(minLength: 4)
                Menu(allowsDirectory ? "其他素材来源" : "选择素材来源") {
                    if allowsDirectory && !showsConfiguredDirectory {
                        Button("使用已配置的素材目录") { bindFolder(nil) }
                    }
                    Button("Windows 素材索引…") { pick(.database) }
                    Button("已有素材清单…") { pick(.inventory) }
                    if showsConfiguredFolderShortcut { Button("导入 Windows 索引…") { importWindowsPresented = true } }
                }
                .fixedSize()
                if bindingFolder && !showsConfiguredFolderShortcut {
                    ProgressView().controlSize(.small).accessibilityLabel("正在检查选片范围")
                }
            }
            .disabled(isDisabled || bindingFolder || model.isBusy)
            if incompatible {
                Text("按参考片剪时，请选择 Windows 素材索引或已有素材清单。")
                    .font(.callout)
                    .foregroundStyle(.orange)
            }
            if let error { Text(error).font(.callout).foregroundStyle(.orange) }
        }
        .fileImporter(isPresented: $pickerPresented, allowedContentTypes: pickerKind.contentTypes) { result in
            guard configurationAtOpen == model.configuration, !isDisabled, !model.isBusy else { return }
            switch result {
            case .success(let url):
                switch pickerKind {
                case .directory:
                    guard allowsDirectory else { return }
                    selectedFolder = url.path
                    bindFolder(url.path)
                case .database:
                    store.updateMaterialSource(MontageContextEditorView.selectedSource(url: url, kind: "database"))
                case .inventory:
                    store.updateMaterialSource(MontageContextEditorView.selectedSource(url: url, kind: "inventory"))
                }
            case .failure(let failure):
                let cocoa = failure as NSError
                if cocoa.domain != NSCocoaErrorDomain || cocoa.code != NSUserCancelledError {
                    error = failure.localizedDescription
                }
            }
        }
        .sheet(isPresented: $importWindowsPresented, onDismiss: {
            if importedWindows, allowsDirectory { bindFolder(selectedFolder) }
            importedWindows = false
        }) {
            RetrievalImportView(onImported: { importedWindows = true })
        }
        .onChange(of: model.configuration) { _, _ in
            error = nil
            selectedFolder = nil
            importedWindows = false
        }
    }

    private var folderButton: some View {
        Button { pick(.directory) } label: {
            VStack(spacing: 13) {
                Image(systemName: "folder.badge.plus")
                    .font(.system(size: 34, weight: .medium))
                    .foregroundStyle(Color.accentColor)
                    .accessibilityHidden(true)
                Text("选择素材文件夹")
                    .font(.system(size: 19, weight: .semibold))
            }
            .frame(maxWidth: .infinity, minHeight: 125)
            .contentShape(Rectangle())
        }
        .montageActionGlass()
        .buttonBorderShape(.roundedRectangle(radius: 14))
        .controlSize(.large)
        .disabled(isDisabled || bindingFolder || model.isBusy)
        .accessibilityIdentifier("production-choose-media-root")
    }

    private func pick(_ kind: SourceFile) {
        error = nil
        configurationAtOpen = model.configuration
        pickerKind = kind
        pickerPresented = true
    }

    private func bindFolder(_ path: String?) {
        error = nil
        if showsConfiguredFolderShortcut { store.updateMaterialSource(nil) }
        bindingFolder = true
        let configuration = model.configuration
        Task {
            defer { bindingFolder = false }
            let bound = await model.bindLocalProductionSource(mediaRoot: path, automaticallyMatchWindows: showsConfiguredFolderShortcut)
            if !bound, configuration == model.configuration, model.message == nil {
                error = "无法确认选片范围。请检查素材目录和已导入的索引。"
            }
        }
    }
}
