plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Default TV URL baked into BuildConfig.TV_URL. Override at build time:
//   gradle -PtvUrl=http://192.168.1.50:8000/tv assembleDebug
val tvUrl: String = (project.findProperty("tvUrl") as String?) ?: "http://192.168.1.50:8000/tv"

android {
    namespace = "dev.guestambient.dream"
    compileSdk = 34

    defaultConfig {
        applicationId = "dev.guestambient.dream"
        minSdk = 21
        targetSdk = 34
        versionCode = 1
        versionName = "1.0.0"
        buildConfigField("String", "TV_URL", "\"${tvUrl}\"")
    }

    buildFeatures {
        buildConfig = true
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

// No third-party dependencies: DreamService and WebView are framework classes,
// which keeps the APK tiny for Android TV devices.
dependencies {
}
