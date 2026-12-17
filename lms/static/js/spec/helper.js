/*
 * decaffeinate suggestions:
 * DS207: Consider shorter variations of null checks
 * Full docs: https://github.com/decaffeinate/decaffeinate/blob/master/docs/suggestions.md
 */
jasmine.stubRequests = () =>
  spyOn($, 'ajax').and.callFake(function(settings) {
    if (settings.url.match(/modx\/.+\/problem_get$/)) {
      return settings.success({html: readFixtures('problem_content.html')});
    } else if ((settings.url === '/calculate') ||
      settings.url.match(/modx\/.+\/goto_position$/) ||
      settings.url.match(/event$/) ||
      settings.url.match(/modx\/.+\/problem_(check|reset|show|save)$/)) {
      // do nothing
    } else {
      throw `External request attempted for ${settings.url}, which is not defined.`;
    }
  })
;

// Stub jQuery.cookie
$.cookie = jasmine.createSpy('jQuery.cookie').and.returnValue('1.0');

// Stub jQuery.qtip
$.fn.qtip = jasmine.createSpy('jQuery.qtip');

// Stub jQuery.scrollTo
$.fn.scrollTo = jasmine.createSpy('jQuery.scrollTo');
