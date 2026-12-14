Feature: Google Photos Picker session and baseUrl refresh
  Guests pick photos in Google's own UI, and the Pi keeps stream URLs fresh in RAM.

  Scenario: Guest picks two photos and they reach the TV feed
    Given a guest named "Alex" on the LAN with two photos ready in Google Photos
    When the guest finishes the Google sign-in and picker flow
    Then the guest is sharing 2 photos
    And the TV snapshot lists those photos under "Alex"

  Scenario: Picker polling is throttled between status checks
    Given a guest with a pending picker session and a 5 second poll interval
    When the portal checks the session twice immediately
    Then only one Picker session poll has been sent

  Scenario: Expired baseUrls are refreshed before the 60 minute limit
    Given a guest named "Alex" on the LAN with two photos ready in Google Photos
    When the guest finishes the Google sign-in and picker flow
    And the photos are re-issued by Google after the refresh threshold
    Then the proxy fetches the photo with the renewed baseUrl
    And the photo list was re-listed 2 times

  Scenario: Upstream expiry triggers a baseUrl refresh and retry
    Given a guest named "Alex" on the LAN with two photos ready in Google Photos
    When the guest finishes the Google sign-in and picker flow
    And the photo's baseUrl expires upstream
    Then the proxy returns the refreshed photo bytes after refresh

  Scenario: An expired access token triggers a refresh and retry
    Given a guest named "Alex" on the LAN with two photos ready in Google Photos
    When the guest finishes the Google sign-in and picker flow
    And the access token is revoked upstream
    Then the proxy refreshes the token and returns the photo bytes
