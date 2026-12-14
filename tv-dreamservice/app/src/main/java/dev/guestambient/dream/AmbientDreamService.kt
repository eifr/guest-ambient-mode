package dev.guestambient.dream

import android.annotation.SuppressLint
import android.graphics.Color
import android.service.dreams.DreamService
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient

/**
 * Minimal Android TV Daydream screensaver that hosts the Pi's /tv kiosk page.
 *
 * The web page owns the slideshow (crossfades, Ken Burns, attribution, QR,
 * burn-in pixel shift, SSE updates). This wrapper only:
 *  - creates a hardware-accelerated WebView pointed at BuildConfig.TV_URL
 *  - disables the WebView's on-disk cache so guest photos are not persisted on
 *    the TV (the server already sends Cache-Control: no-store)
 *  - tears everything down and clears the cache when the screensaver stops
 *  - lets BACK on the remote dismiss the screensaver
 *
 * It is intentionally dependency-free (framework WebView + DreamService).
 */
class AmbientDreamService : DreamService() {

    private var webView: WebView? = null

    @SuppressLint("SetJavaScriptEnabled")
    override fun onDreamingStarted() {
        super.onDreamingStarted()
        setFullscreen(true)
        setInteractive(true)
        setShouldShowClock(false)

        val wv = WebView(this).apply {
            setBackgroundColor(Color.BLACK)
            setLayerType(View.LAYER_TYPE_HARDWARE, null)
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                // Ephemeral: guest photos are streamed and must not be cached on disk.
                cacheMode = WebSettings.LOAD_NO_CACHE
                mediaPlaybackRequiresUserGesture = false
                loadsImagesAutomatically = true
            }
            webViewClient = WebViewClient()
            loadUrl(BuildConfig.TV_URL)
        }
        webView = wv
        setContentView(wv)
    }

    override fun onDreamingStopped() {
        releaseWebView()
        super.onDreamingStopped()
    }

    override fun onDetachedFromWindow() {
        releaseWebView()
        super.onDetachedFromWindow()
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if (event.keyCode == KeyEvent.KEYCODE_BACK && event.action == KeyEvent.ACTION_UP) {
            finish()
            return true
        }
        return super.dispatchKeyEvent(event)
    }

    private fun releaseWebView() {
        val wv = webView ?: return
        webView = null
        try {
            wv.stopLoading()
            wv.loadUrl("about:blank")
            wv.clearCache(true)
            wv.clearHistory()
            (wv.parent as? ViewGroup)?.removeView(wv)
            wv.destroy()
        } catch (_: Exception) {
            // Best-effort teardown while the dream window is being destroyed.
        }
    }
}
