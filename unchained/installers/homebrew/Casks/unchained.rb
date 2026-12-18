cask "unchained" do
  version "0.5.7"
  sha256 "654a498bafe37231ebf2e063111afa22ac8e94f5e9337cacaa53336f845baab9"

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
