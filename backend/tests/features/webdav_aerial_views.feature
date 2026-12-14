Feature: Read-only WebDAV bridge for Aerial Views
  Aerial Views lists the Pi's WebDAV endpoint with PROPFIND and streams image files natively.

  Scenario: Aerial Views discovers a sharing guest's photos
    Given a sharing guest named "Alex" with 2 photos
    When Aerial Views sends PROPFIND to "/webdav/" with Depth "1"
    Then the WebDAV response status is 207
    And the multistatus lists a guest collection with two image files
    When Aerial Views sends GET for the first image file
    Then the WebDAV response status is 200
    And the response is the photo bytes with an image content type

  Scenario: Departing guest vanishes from the WebDAV listing
    Given a sharing guest named "Alex" with 2 photos
    When the guest leaves through the portal
    Then the WebDAV root lists no guest collections
    And fetching the removed guest's image returns 404

  Scenario: WebDAV is read-only
    Given a sharing guest named "Alex" with 2 photos
    When a client sends PUT to the guest's first image file
    Then the WebDAV response status is 405
