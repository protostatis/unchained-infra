cask "unchained" do
  version "0.5.6"
  sha256 "db741922529d708c4135c7c4b8ae39238beadb17ce11058a27ff744337716abc"

  # Public download; the account gate is in the app's Connect step, not here.
  url "https://unchainedsky.com/web/download-desktop",
      verified: "unchainedsky.com"
  name "Unchained"
  desc "Chat and its own Chromium, with the agent driving that browser"
  homepage "https://unchainedsky.com/desktop"

  depends_on arch: :arm64
  depends_on macos: ">= :ventura"

  app "Unchained.app"

  livecheck do
    skip "Pinned to the published build; bump with installers/homebrew/README.md"
  end

  zap trash: [
    "~/Library/Application Support/Unchained",
    "~/Library/Caches/com.unchainedsky.desktop",
    "~/Library/Preferences/com.unchainedsky.desktop.plist",
  ]
end
