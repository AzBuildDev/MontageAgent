import Foundation
import SwiftUI

enum MontageLanguage: String, CaseIterable, Identifiable {
    case english = "en"
    case simplifiedChinese = "zh-Hans"

    static let preferenceKey = "montage.interface.language"

    var id: String { rawValue }
    var locale: Locale { Locale(identifier: rawValue) }

    var name: String {
        switch self {
        case .english: "English"
        case .simplifiedChinese: "简体中文"
        }
    }

    init(locale: Locale) {
        self = locale.language.languageCode?.identifier == "zh" ? .simplifiedChinese : .english
    }

    func text(_ source: String) -> String {
        guard let path = Bundle.main.path(forResource: rawValue, ofType: "lproj"),
              let resources = Bundle(path: path) else { return source }
        return resources.localizedString(forKey: source, value: source, table: nil)
    }
}

struct MontageLocalizedText: View {
    @Environment(\.locale) private var locale
    private let source: String

    init(_ source: String) { self.source = source }

    var body: some View {
        Text(verbatim: MontageLanguage(locale: locale).text(source))
    }
}

struct MontageLocalizedFormat: View {
    @Environment(\.locale) private var locale
    let source: String
    let arguments: [CVarArg]

    var body: some View {
        let format = MontageLanguage(locale: locale).text(source)
        Text(verbatim: String(format: format, locale: locale, arguments: arguments))
    }
}
