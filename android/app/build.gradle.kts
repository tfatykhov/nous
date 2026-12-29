// `:app` — Nous Companion for Android (spec §7). Compose UI over `:core`.
// Compiled and tested in CI (Temurin 21 + Android SDK); this module is
// excluded from the build on a machine without an SDK.
plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.kotlin.serialization)
}

android {
    namespace = "us.fatykhov.nous.companion"
    compileSdk = 37

    defaultConfig {
        applicationId = "us.fatykhov.nous.companion"   // must equal NOUS_A2UI_ANDROID_PACKAGE (spec §6.7)
        minSdk = 26
        targetSdk = 37
        // 1000 + CI run number, so a local build (versionCode 1) never installs over a CI build.
        versionCode = (System.getenv("GITHUB_RUN_NUMBER")?.toIntOrNull()?.plus(1000)) ?: 1
        // The release tag in android.yml is the same text; its job `release` compares the two.
        versionName = System.getenv("GITHUB_RUN_NUMBER")?.let { "0.1.$it-beta" } ?: "0.1.0-local"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    buildTypes {
        debug { isMinifyEnabled = false }
        // beta: no R8 (spec §7.1). Signed with this machine's debug key, so the APK installs
        // as it is; android.yml signs the one it publishes with the beta key (spec §11).
        // It is not debuggable, and it uses the main network config: https, system CAs only.
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("debug")
        }
    }

    buildFeatures { compose = true }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    testOptions {
        unitTests.isIncludeAndroidResources = true
        unitTests.isReturnDefaultValues = true
    }
}

kotlin {
    compilerOptions { jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17) }
}

dependencies {
    implementation(project(":core"))
    implementation(platform(libs.compose.bom))
    implementation(libs.compose.ui)
    implementation(libs.compose.ui.graphics)
    implementation(libs.compose.foundation)
    implementation(libs.compose.material3)
    implementation(libs.compose.ui.tooling.preview)
    implementation(libs.activity.compose)
    implementation(libs.lifecycle.runtime.compose)
    implementation(libs.lifecycle.viewmodel.compose)
    implementation(libs.lifecycle.process)
    implementation(libs.core.ktx)
    implementation(libs.work.runtime)
    implementation(libs.datastore.preferences)
    implementation(libs.okhttp)
    implementation(libs.kotlinx.serialization.json)
    implementation(libs.kotlinx.coroutines.android)
    implementation(platform(libs.firebase.bom))
    implementation(libs.firebase.messaging)

    testImplementation(libs.junit)
    testImplementation(libs.kotlin.test.junit)
    testImplementation(libs.robolectric)
    testImplementation(libs.androidx.test.core)
    testImplementation(libs.kotlinx.coroutines.test)
    // A real socket for the device-token header and redirect tests, from the same OkHttp release.
    testImplementation(libs.okhttp.mockwebserver)
    testImplementation(libs.okhttp.tls)
    testImplementation(platform(libs.compose.bom))
    testImplementation(libs.compose.ui.test.junit4)
    debugImplementation(libs.compose.ui.test.manifest)
    // Only for what no test on a computer can tell: the web view of the device.
    androidTestImplementation(libs.junit)
    androidTestImplementation(libs.androidx.test.runner)
}

tasks.withType<Test>().configureEach {
    workingDir = projectDir
    systemProperty("nous.repoRoot", "../..")
    // The app writes times in the zone of the phone: here always UTC, whatever the computer uses.
    systemProperty("user.timezone", "UTC")
    val root = rootProject.layout.projectDirectory.dir("..")
    inputs.dir(root.dir("nous/a2ui/catalogs")).withPathSensitivity(PathSensitivity.RELATIVE).withPropertyName("catalogs")
    inputs.dir(root.dir("tests/fixtures/a2ui")).withPathSensitivity(PathSensitivity.RELATIVE).withPropertyName("fixtures")
    inputs.dir(root.dir("tests/fixtures/chat")).withPathSensitivity(PathSensitivity.RELATIVE).withPropertyName("chatFixtures")
    inputs.file(root.file("android/catalog-coverage.json")).withPathSensitivity(PathSensitivity.RELATIVE).withPropertyName("manifest")
    maxHeapSize = "2g"
    testLogging { events("failed"); exceptionFormat = org.gradle.api.tasks.testing.logging.TestExceptionFormat.FULL }
}
