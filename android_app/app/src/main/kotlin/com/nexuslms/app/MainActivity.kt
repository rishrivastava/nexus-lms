package com.nexuslms.app

import android.annotation.SuppressLint
import android.app.Activity
import android.app.DownloadManager
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.os.Bundle
import android.os.Environment
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import com.nexuslms.app.ui.theme.NexusLMSTheme

class MainActivity : ComponentActivity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    enableEdgeToEdge()
    setContent {
      NexusLMSTheme {
        Surface(
          modifier = Modifier
            .fillMaxSize()
            .systemBarsPadding()
            .imePadding(),
          color = MaterialTheme.colorScheme.background
        ) {
          LmsPortalScreen()
        }
      }
    }
  }
}

private const val PREFS_NAME = "nexus_lms_prefs"
private const val KEY_SERVER_URL = "server_url"
private const val KEY_BUILT_URL = "built_server_url"

private fun resolveInitialPortalUrl(context: Context): String {
  val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
  val builtUrl = BuildConfig.LMS_BASE_URL.trim().trimEnd('/')
  val lastBuiltUrl = prefs.getString(KEY_BUILT_URL, null)
  val savedUrl = prefs.getString(KEY_SERVER_URL, null)

  // Refresh saved URL automatically when a newer APK BuildConfig URL is shipped
  if (lastBuiltUrl != builtUrl || savedUrl.isNullOrBlank()) {
    prefs.edit()
      .putString(KEY_BUILT_URL, builtUrl)
      .putString(KEY_SERVER_URL, builtUrl)
      .apply()
    return builtUrl
  }
  return savedUrl.trim().trimEnd('/')
}

private fun savePortalUrl(context: Context, newUrl: String): String {
  val clean = newUrl.trim().trimEnd('/')
  context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    .edit()
    .putString(KEY_SERVER_URL, clean)
    .apply()
  return clean
}

@SuppressLint("SetJavaScriptEnabled")
@Composable
fun LmsPortalScreen() {
  val context = LocalContext.current
  var baseUrl by remember { mutableStateOf(resolveInitialPortalUrl(context)) }
  val latestBaseUrl by rememberUpdatedState(baseUrl)
  var loadProgress by remember { mutableIntStateOf(0) }
  var isLoading by remember { mutableStateOf(true) }
  var hasNetworkError by remember { mutableStateOf(false) }
  var errorDescription by remember { mutableStateOf<String?>(null) }
  var showServerDialog by remember { mutableStateOf(false) }
  var serverInputText by remember(baseUrl) { mutableStateOf(baseUrl) }
  var customFullscreenView by remember { mutableStateOf<View?>(null) }
  var customViewCallback by remember { mutableStateOf<WebChromeClient.CustomViewCallback?>(null) }
  var pendingFileCallback by remember { mutableStateOf<ValueCallback<Array<Uri>>?>(null) }
  var webViewRef by remember { mutableStateOf<WebView?>(null) }

  val fileChooserLauncher = rememberLauncherForActivityResult(
    contract = ActivityResultContracts.StartActivityForResult()
  ) { result ->
    val callback = pendingFileCallback
    pendingFileCallback = null
    if (callback == null) return@rememberLauncherForActivityResult

    val uris: Array<Uri>? = if (result.resultCode == Activity.RESULT_OK && result.data != null) {
      val data = result.data
      val clipData = data?.clipData
      if (clipData != null && clipData.itemCount > 0) {
        Array(clipData.itemCount) { i -> clipData.getItemAt(i).uri }
      } else {
        WebChromeClient.FileChooserParams.parseResult(result.resultCode, data)
      }
    } else {
      null
    }
    callback.onReceiveValue(uris)
  }

  BackHandler(enabled = customFullscreenView != null || webViewRef?.canGoBack() == true) {
    if (customFullscreenView != null) {
      customViewCallback?.onCustomViewHidden()
      customFullscreenView = null
      customViewCallback = null
    } else if (webViewRef?.canGoBack() == true) {
      webViewRef?.goBack()
    }
  }

  DisposableEffect(Unit) {
    onDispose {
      CookieManager.getInstance().flush()
    }
  }

  Box(modifier = Modifier.fillMaxSize()) {
    AndroidView(
      modifier = Modifier.fillMaxSize(),
      factory = { ctx ->
        WebView(ctx).apply {
          layoutParams = ViewGroup.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.MATCH_PARENT
          )

          val cookieManager = CookieManager.getInstance()
          cookieManager.setAcceptCookie(true)
          cookieManager.setAcceptThirdPartyCookies(this, true)

          settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            loadWithOverviewMode = true
            useWideViewPort = true
            setSupportZoom(true)
            builtInZoomControls = true
            displayZoomControls = false
            allowContentAccess = true
            allowFileAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            mediaPlaybackRequiresUserGesture = false
            userAgentString = "$userAgentString NexusLMSAndroid/1.0"
          }

          setDownloadListener { url, userAgent, contentDisposition, mimeType, _ ->
            try {
              val request = DownloadManager.Request(Uri.parse(url))
              request.setMimeType(mimeType)
              val cookies = CookieManager.getInstance().getCookie(url)
              if (!cookies.isNullOrBlank()) {
                request.addRequestHeader("Cookie", cookies)
              }
              request.addRequestHeader("User-Agent", userAgent)
              val fileName = URLUtil.guessFileName(url, contentDisposition, mimeType)
              request.setTitle(fileName)
              request.setDescription("Downloading $fileName")
              request.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
              request.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, fileName)
              val dm = ctx.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
              dm.enqueue(request)
              Toast.makeText(ctx, "Downloading $fileName...", Toast.LENGTH_SHORT).show()
            } catch (e: Exception) {
              try {
                ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
              } catch (_: Exception) {
                Toast.makeText(ctx, "Unable to download file", Toast.LENGTH_SHORT).show()
              }
            }
          }

          webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
              isLoading = true
              hasNetworkError = false
              errorDescription = null
            }

            override fun onPageFinished(view: WebView?, url: String?) {
              isLoading = false
              loadProgress = 100
              CookieManager.getInstance().flush()
            }

            override fun onReceivedError(
              view: WebView?,
              request: WebResourceRequest?,
              error: WebResourceError?
            ) {
              if (request?.isForMainFrame == true) {
                hasNetworkError = true
                errorDescription = error?.description?.toString() ?: "Unable to connect to LMS server."
                isLoading = false
              }
            }

            override fun shouldOverrideUrlLoading(
              view: WebView?,
              request: WebResourceRequest?
            ): Boolean {
              val uri = request?.url ?: return false
              val scheme = uri.scheme?.lowercase() ?: return false
              val host = uri.host?.lowercase() ?: ""
              val configuredHost = Uri.parse(latestBaseUrl).host?.lowercase() ?: ""

              // Keep internal portal navigation in WebView
              if ((scheme == "https" || scheme == "http") && host == configuredHost) {
                return false
              }

              // Open external links (YouTube app, Google Meet, Zoom, WhatsApp, tel, mailto) cleanly
              return try {
                val intent = Intent(Intent.ACTION_VIEW, uri)
                ctx.startActivity(intent)
                true
              } catch (_: Exception) {
                false
              }
            }
          }

          webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView?, newProgress: Int) {
              loadProgress = newProgress
              if (newProgress >= 100) {
                isLoading = false
              }
            }

            override fun onShowFileChooser(
              webView: WebView?,
              filePathCallback: ValueCallback<Array<Uri>>?,
              fileChooserParams: FileChooserParams?
            ): Boolean {
              pendingFileCallback?.onReceiveValue(null)
              pendingFileCallback = filePathCallback
              return try {
                val intent = fileChooserParams?.createIntent() ?: Intent(Intent.ACTION_GET_CONTENT).apply {
                  addCategory(Intent.CATEGORY_OPENABLE)
                  type = "*/*"
                }
                fileChooserLauncher.launch(intent)
                true
              } catch (_: Exception) {
                pendingFileCallback = null
                Toast.makeText(ctx, "No file picker available", Toast.LENGTH_SHORT).show()
                false
              }
            }

            override fun onShowCustomView(view: View?, callback: CustomViewCallback?) {
              customFullscreenView = view
              customViewCallback = callback
            }

            override fun onHideCustomView() {
              customFullscreenView = null
              customViewCallback = null
            }
          }

          loadUrl(baseUrl)
          webViewRef = this
        }
      }
    )

    if (isLoading && loadProgress in 1..99) {
      LinearProgressIndicator(
        progress = { loadProgress / 100f },
        modifier = Modifier
          .fillMaxWidth()
          .height(3.dp)
          .align(Alignment.TopCenter)
      )
    }

    if (hasNetworkError) {
      Surface(
        modifier = Modifier.fillMaxSize(),
        color = MaterialTheme.colorScheme.background
      ) {
        Column(
          modifier = Modifier
            .fillMaxSize()
            .padding(28.dp),
          horizontalAlignment = Alignment.CenterHorizontally,
          verticalArrangement = Arrangement.Center
        ) {
          Text(
            text = "Connection Unavailable",
            style = MaterialTheme.typography.headlineSmall,
            fontWeight = FontWeight.Bold
          )
          Spacer(modifier = Modifier.height(10.dp))
          Text(
            text = errorDescription ?: "Could not reach the LMS portal.",
            style = MaterialTheme.typography.bodyMedium,
            textAlign = TextAlign.Center,
            color = MaterialTheme.colorScheme.onSurfaceVariant
          )
          Spacer(modifier = Modifier.height(6.dp))
          Text(
            text = baseUrl,
            style = MaterialTheme.typography.labelMedium,
            textAlign = TextAlign.Center,
            color = MaterialTheme.colorScheme.primary
          )
          Spacer(modifier = Modifier.height(24.dp))
          Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Button(
              onClick = {
                hasNetworkError = false
                isLoading = true
                webViewRef?.loadUrl(baseUrl)
              }
            ) {
              Text("Retry")
            }
            OutlinedButton(onClick = { showServerDialog = true }) {
              Text("Change Server URL")
            }
          }
        }
      }
    }

    if (customFullscreenView != null) {
      AndroidView(
        modifier = Modifier.fillMaxSize(),
        factory = { ctx ->
          FrameLayout(ctx).apply {
            (customFullscreenView?.parent as? ViewGroup)?.removeView(customFullscreenView)
            addView(customFullscreenView)
          }
        }
      )
    }
  }

  if (showServerDialog) {
    AlertDialog(
      onDismissRequest = { showServerDialog = false },
      title = { Text("LMS Portal Server URL") },
      text = {
        Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
          Text(
            text = "Enter your active HTTPS LMS URL (e.g. your Cloudflare tunnel or permanent Play Store domain).",
            style = MaterialTheme.typography.bodySmall
          )
          OutlinedTextField(
            value = serverInputText,
            onValueChange = { serverInputText = it },
            singleLine = true,
            label = { Text("https://...") },
            modifier = Modifier.fillMaxWidth()
          )
        }
      },
      confirmButton = {
        Button(
          onClick = {
            if (serverInputText.startsWith("https://")) {
              val updated = savePortalUrl(context, serverInputText)
              baseUrl = updated
              hasNetworkError = false
              isLoading = true
              showServerDialog = false
              webViewRef?.loadUrl(updated)
            } else {
              Toast.makeText(context, "URL must start with https://", Toast.LENGTH_SHORT).show()
            }
          }
        ) {
          Text("Save & Connect")
        }
      },
      dismissButton = {
        TextButton(onClick = { showServerDialog = false }) {
          Text("Cancel")
        }
      }
    )
  }
}
