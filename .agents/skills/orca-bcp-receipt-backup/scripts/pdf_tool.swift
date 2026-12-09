import Foundation
import PDFKit

func printUsageAndExit() -> Never {
    fputs("Usage:\n  pdf_tool info <pdf_path>\n  pdf_tool append <target_pdf> <add_pdf>\n  pdf_tool count_dir <dir_path>\n  pdf_tool verify_tenken <dir_path>\n  pdf_tool extract_dir <dir_path>\n  pdf_tool extract_paths  (reads 1 path per line from stdin)\n", stderr)
    exit(1)
}

func listPDFs(in dirPath: String) -> [String] {
    guard let items = try? FileManager.default.contentsOfDirectory(atPath: dirPath) else {
        fputs("Failed to list dir: \(dirPath)\n", stderr)
        exit(2)
    }
    return items.filter { !$0.hasPrefix(".") && $0.lowercased().hasSuffix(".pdf") }.sorted()
}

func jsonEscape(_ s: String) -> String {
    guard let data = try? JSONSerialization.data(withJSONObject: [s], options: []),
          let str = String(data: data, encoding: .utf8) else {
        return "\"\""
    }
    return String(str.dropFirst().dropLast())
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    printUsageAndExit()
}

let cmd = args[1]

switch cmd {
case "info":
    guard args.count >= 3 else { printUsageAndExit() }
    let path = args[2]
    let url = URL(fileURLWithPath: path)
    guard let doc = PDFDocument(url: url) else {
        fputs("Failed to open PDF: \(path)\n", stderr)
        exit(2)
    }
    let firstText = doc.pageCount > 0 ? (doc.page(at: 0)?.string ?? "") : ""
    let preview = String(firstText.prefix(300))
    print("{\"pageCount\": \(doc.pageCount), \"textPreview\": \(jsonEscape(preview))}")

case "append":
    guard args.count >= 4 else { printUsageAndExit() }
    let targetPath = args[2]
    let addPath = args[3]
    let targetURL = URL(fileURLWithPath: targetPath)
    let addURL = URL(fileURLWithPath: addPath)

    guard let targetDoc = PDFDocument(url: targetURL) else {
        fputs("Failed to open target PDF: \(targetPath)\n", stderr)
        exit(2)
    }
    guard let addDoc = PDFDocument(url: addURL) else {
        fputs("Failed to open add PDF: \(addPath)\n", stderr)
        exit(3)
    }
    for i in 0..<addDoc.pageCount {
        if let page = addDoc.page(at: i) {
            targetDoc.insert(page, at: targetDoc.pageCount)
        }
    }
    let tmpURL = URL(fileURLWithPath: targetPath + ".\(ProcessInfo.processInfo.processIdentifier).tmp.pdf")
    guard targetDoc.write(to: tmpURL) else {
        try? FileManager.default.removeItem(at: tmpURL)
        fputs("Failed to write merged PDF: \(targetPath)\n", stderr)
        exit(4)
    }
    do {
        _ = try FileManager.default.replaceItemAt(targetURL, withItemAt: tmpURL)
    } catch {
        try? FileManager.default.removeItem(at: tmpURL)
        fputs("Failed to replace target PDF: \(error.localizedDescription)\n", stderr)
        exit(5)
    }
    print(targetDoc.pageCount)

case "count_dir":
    guard args.count >= 3 else { printUsageAndExit() }
    let dirPath = args[2]
    let pdfs = listPDFs(in: dirPath)
    var totalPages = 0
    var multiPageFiles: [String] = []
    for name in pdfs {
        autoreleasepool {
            let full = (dirPath as NSString).appendingPathComponent(name)
            guard let doc = PDFDocument(url: URL(fileURLWithPath: full)) else {
                fputs("Invalid PDF: \(full)\n", stderr)
                exit(3)
            }
            let pc = doc.pageCount
            totalPages += pc
            if pc > 1 {
                multiPageFiles.append(jsonEscape("\(name):\(pc)"))
            }
        }
    }
    print("{\"fileCount\": \(pdfs.count), \"totalPages\": \(totalPages), \"multiPageFiles\": [\(multiPageFiles.joined(separator: ", "))]}")

case "verify_tenken":
    guard args.count >= 3 else { printUsageAndExit() }
    let dirPath = args[2]
    let pdfs = listPDFs(in: dirPath)
    var totalPages = 0
    var multiCount = 0
    var tenkenCount = 0
    var zeroCrossCount = 0
    var nonTenkenFiles: [String] = []
    for name in pdfs {
        autoreleasepool {
            let full = (dirPath as NSString).appendingPathComponent(name)
            guard let doc = PDFDocument(url: URL(fileURLWithPath: full)) else {
                fputs("Invalid PDF: \(full)\n", stderr)
                exit(3)
            }
            totalPages += doc.pageCount
            if doc.pageCount > 1 { multiCount += 1 }
            let txt = doc.string ?? ""
            if txt.contains("点検用") {
                tenkenCount += 1
            } else {
                nonTenkenFiles.append(jsonEscape(name))
            }
            if txt.contains("０×") { zeroCrossCount += 1 }
        }
    }
    print("{\"fileCount\": \(pdfs.count), \"totalPages\": \(totalPages), \"multiPageCount\": \(multiCount), \"tenkenCount\": \(tenkenCount), \"zeroCrossCount\": \(zeroCrossCount), \"nonTenkenFiles\": [\(nonTenkenFiles.joined(separator: ", "))]}")

case "extract_dir":
    guard args.count >= 3 else { printUsageAndExit() }
    let dirPath = args[2]
    let pdfs = listPDFs(in: dirPath)
    let birthRegex = try! NSRegularExpression(pattern: "([明大昭平令][０-９0-9　 ]+．[０-９0-9　 ]+．[０-９0-9　 ]+)([男女])")
    let diagRegex = try! NSRegularExpression(pattern: "^（[０-９0-9]+）")
    let dashRegex = try! NSRegularExpression(pattern: "^[—―─\\-]+$")
    let dateStartRegex = try! NSRegularExpression(pattern: "^[明大昭平令][０-９0-9　 ]+年")
    let outcomeRegex = try! NSRegularExpression(pattern: "^(治ゆ|死亡|中止|移行)")
    let multCountRegex = try! NSRegularExpression(pattern: "^[０-９0-9,]+×")
    let rxDoseRegex = try! NSRegularExpression(pattern: "(?:^|[ 　])０×")
    let diagSkip: Set<String> = ["傷", "病", "名", "対象の傷病名がありません"]

    let kanaRect = CGRect(x: 45, y: 684, width: 185, height: 15)
    let kanjiRect = CGRect(x: 45, y: 665, width: 185, height: 18)
    let leftDiagRect = CGRect(x: 38, y: 567, width: 252, height: 70)
    let tekiyoRect = CGRect(x: 310, y: 145, width: 275, height: 420)

    func appendBlockLine(_ cur: String, _ next: String) -> String {
        let nr = NSRange(next.startIndex..<next.endIndex, in: next)
        if next.hasPrefix("０×") || multCountRegex.firstMatch(in: next, range: nr) != nil || next.hasPrefix("（計") {
            return cur + " " + next
        }
        return cur + next
    }

    for name in pdfs {
        autoreleasepool {
            let full = (dirPath as NSString).appendingPathComponent(name)
            guard let doc = PDFDocument(url: URL(fileURLWithPath: full)) else {
                fputs("Invalid PDF: \(full)\n", stderr)
                exit(3)
            }
            let ptNum = name.components(separatedBy: "_").first ?? ""
            let pageCount = doc.pageCount

            var fullText = ""
            for p in 0..<pageCount {
                if let s = doc.page(at: p)?.string {
                    fullText += s + "\n"
                }
            }
            let isTenken = fullText.contains("点検用")
            let hasZeroCross = fullText.contains("０×")

            var nameKanji = ""
            var nameKana = ""
            var birthRaw = ""
            var sex = ""
            var diagnoses: [String] = []

            if pageCount > 0, let p0 = doc.page(at: 0) {
                nameKana = (p0.selection(for: kanaRect)?.string ?? "")
                    .replacingOccurrences(of: "\n", with: " ")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                nameKanji = (p0.selection(for: kanjiRect)?.string ?? "")
                    .replacingOccurrences(of: "\n", with: " ")
                    .trimmingCharacters(in: .whitespacesAndNewlines)

                let p0Lines = (p0.string ?? "")
                    .components(separatedBy: "\n")
                    .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                for line in p0Lines {
                    let r = NSRange(line.startIndex..<line.endIndex, in: line)
                    if let m = birthRegex.firstMatch(in: line, range: r) {
                        let ns = line as NSString
                        birthRaw = ns.substring(with: m.range(at: 1)).trimmingCharacters(in: .whitespacesAndNewlines)
                        sex = ns.substring(with: m.range(at: 2))
                        break
                    }
                }

                if let leftStr = p0.selection(for: leftDiagRect)?.string {
                    let leftLines = leftStr.components(separatedBy: "\n")
                        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                        .filter { !$0.isEmpty }
                    for l in leftLines {
                        let r = NSRange(l.startIndex..<l.endIndex, in: l)
                        if diagSkip.contains(l) || dashRegex.firstMatch(in: l, range: r) != nil { continue }
                        if diagRegex.firstMatch(in: l, range: r) != nil {
                            diagnoses.append(l)
                        } else if !diagnoses.isEmpty {
                            diagnoses[diagnoses.count - 1] += l
                        }
                    }
                }
            }

            var prescriptions: [String] = []
            var clinicalItems: [String] = []
            var currentBlock: String? = nil
            var seenStar = false

            func flushBlock() {
                guard let blk = currentBlock, !blk.isEmpty else { return }
                let br = NSRange(blk.startIndex..<blk.endIndex, in: blk)
                if rxDoseRegex.firstMatch(in: blk, range: br) != nil {
                    prescriptions.append(blk)
                } else {
                    clinicalItems.append(blk)
                }
                currentBlock = nil
            }

            for p in 0..<pageCount {
                guard let page = doc.page(at: p),
                      let selStr = page.selection(for: tekiyoRect)?.string else { continue }
                let lines = selStr.components(separatedBy: "\n")
                    .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                for l in lines {
                    if l.isEmpty || l == "レセプト" || l == "点検用レセプト" { continue }
                    let r = NSRange(l.startIndex..<l.endIndex, in: l)
                    if dashRegex.firstMatch(in: l, range: r) != nil { continue }

                    if l.hasPrefix("＊") {
                        seenStar = true
                        flushBlock()
                        currentBlock = l
                    } else if !seenStar {
                        if diagRegex.firstMatch(in: l, range: r) != nil {
                            diagnoses.append(l)
                        } else if !diagnoses.isEmpty
                                    && dateStartRegex.firstMatch(in: l, range: r) == nil
                                    && outcomeRegex.firstMatch(in: l, range: r) == nil {
                            diagnoses[diagnoses.count - 1] += l
                        }
                    } else if let cur = currentBlock {
                        currentBlock = appendBlockLine(cur, l)
                    }
                }
            }
            flushBlock()

            let rec: [String: Any] = [
                "filename": name,
                "ptNum": ptNum,
                "pageCount": pageCount,
                "tenken": isTenken,
                "zeroCross": hasZeroCross,
                "nameKanji": nameKanji,
                "nameKana": nameKana,
                "birthRaw": birthRaw,
                "sex": sex,
                "diagnoses": diagnoses,
                "prescriptions": prescriptions,
                "clinicalItems": clinicalItems
            ]
            if let jsonData = try? JSONSerialization.data(withJSONObject: rec, options: []),
               let jsonStr = String(data: jsonData, encoding: .utf8) {
                print(jsonStr)
            }
        }
    }

case "extract_paths":
    while let rawLine = readLine() {
        let path = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
        if path.isEmpty { continue }
        autoreleasepool {
            guard let doc = PDFDocument(url: URL(fileURLWithPath: path)) else {
                let errObj: [String: Any] = [
                    "path": path,
                    "error": true,
                    "pageCount": 0,
                    "text": ""
                ]
                if let d = try? JSONSerialization.data(withJSONObject: errObj, options: []),
                   let s = String(data: d, encoding: .utf8) {
                    print(s)
                }
                return
            }
            let pc = doc.pageCount
            var parts: [String] = []
            parts.reserveCapacity(pc)
            for p in 0..<pc {
                if let s = doc.page(at: p)?.string {
                    parts.append(s)
                }
            }
            let obj: [String: Any] = [
                "path": path,
                "error": false,
                "pageCount": pc,
                "text": parts.joined(separator: "\n")
            ]
            if let d = try? JSONSerialization.data(withJSONObject: obj, options: []),
               let s = String(data: d, encoding: .utf8) {
                print(s)
            }
        }
    }

default:
    printUsageAndExit()
}
