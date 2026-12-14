import Foundation
import Security

let args = CommandLine.arguments
guard args.count == 3, ["read", "write"].contains(args[1]), !args[2].isEmpty else {
    exit(2)
}
#if RECALL
let service = "com.mtgbuddy.aparecium.recall.tokyo"
let label = "Aparecium · Recall Tokyo API Key"
#else
let service = "com.mtgbuddy.aparecium.seatalk"
let label = "Aparecium · SeaTalk App Secret"
#endif
let key: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: service,
    kSecAttrAccount as String: args[2]
]

var status: OSStatus
if args[1] == "write" {
    let secret = FileHandle.standardInput.readDataToEndOfFile()
    guard !secret.isEmpty, secret.count <= 4096 else { exit(2) }
    status = SecItemUpdate(key as CFDictionary, [kSecValueData as String: secret] as CFDictionary)
    if status == errSecItemNotFound {
        var item = key
        item[kSecAttrLabel as String] = label
        item[kSecValueData as String] = secret
        status = SecItemAdd(item as CFDictionary, nil)
    }
} else {
    var query = key
    query[kSecReturnData as String] = true
    query[kSecMatchLimit as String] = kSecMatchLimitOne
    var result: CFTypeRef?
    status = SecItemCopyMatching(query as CFDictionary, &result)
    if status == errSecSuccess, let secret = result as? Data {
        FileHandle.standardOutput.write(secret)
        exit(0)
    }
}
if status != errSecSuccess {
    FileHandle.standardError.write(Data("macOS Keychain status: \(status)\n".utf8))
    exit(1)
}
